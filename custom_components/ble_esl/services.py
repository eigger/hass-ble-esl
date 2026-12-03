"""The ble_esl.write / ble_esl.write_guarded services and the BLE write pipeline.

A write goes: resolve targets -> render (executor) -> [debounce] -> encode
(executor, started before queueing) -> BLE lock -> connect + transfer with
retries. Services are registered once per Home Assistant instance in
async_setup(); handlers look up the targeted config entries at call time.
"""

from __future__ import annotations

import asyncio
from asyncio import Future, Lock
from collections.abc import Awaitable, Callable, Mapping
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import logging
import time
from typing import Any, Literal, cast

from blesession import (
    Attempt,
    DeviceError,
    Failure,
    GattMismatch,
    NotificationTimeout,
    SessionDropped,
    WriteTimeout,
    default_retry_if,
    fallback_report,
    placement,
    report_attempt,
    run_attempts,
    stages,
)
from blesession.hass import ble_device_or_raise, radio_facts
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.service import (
    async_extract_config_entry_ids,
    async_register_admin_service,
)
from homeassistant.util.dt import now
from PIL import Image, ImageColor
import voluptuous as vol

from .const import (
    CONF_DEBOUNCE_MS,
    CONF_MODEL,
    CONF_PREVENT_DUPLICATE_SEND,
    CONF_RETRY_COUNT,
    DATA_LOCK,
    DEFAULT_DEBOUNCE_MS,
    DEFAULT_MODEL,
    DEFAULT_PREVENT_DUPLICATE_SEND,
    DEFAULT_RETRY_COUNT,
    DOMAIN,
    SERVICE_FLASH_LED,
    SERVICE_WRITE,
    SERVICE_WRITE_GUARDED,
)
from .data import BleEslRuntimeData
from .device import resolve_preset
from .esl_ble import WriteResult
from .esl_ble.base import (
    ATTEMPT_TIMEOUT_S,
    RETRY_BACKOFF_S,
    STAGE_MAP,
    DevicePreset,
    LedFlash,
    led_channels,
)
from .esl_ble.wolink.const import ERROR_UNLOCK_FAILED
from .renderer import encode_png, render_image
from .types import BleEslConfigEntry
from .untrusted_render import render_untrusted
from .yaml11 import repair_yaml11_keys

_LOGGER = logging.getLogger(__name__)
# Entries already told that an automation still carries an older designer source.
_LEGACY_DESIGN_WARNED: set[str] = set()


def _note_legacy_design(hass: HomeAssistant, entry: BleEslConfigEntry) -> None:
    """Say once per tag that an action still carries a designer source nothing reads."""
    if entry.entry_id in _LEGACY_DESIGN_WARNED:
        return
    _LEGACY_DESIGN_WARNED.add(entry.entry_id)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"legacy_design_{entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="legacy_design",
        translation_placeholders={"name": entry.title},
    )
    _LOGGER.warning(
        "ble_esl.write for %s carries a designer source (design) that is no longer used: "
        "it runs from its payload as it was when saved. Open the automation in the ESL Manager "
        "and save it again to bring the payload up to date",
        entry.title,
    )


@callback
def clear_legacy_design_notice(hass: HomeAssistant, entry_id: str) -> None:
    """Forget the notice for a tag that is unloaded or removed."""
    _LEGACY_DESIGN_WARNED.discard(entry_id)
    ir.async_delete_issue(hass, DOMAIN, f"legacy_design_{entry_id}")


# imagespec's one-letter color shorthands, on top of the names and #RGB /
# #RRGGBB that PIL understands.
_COLOR_SHORTHANDS = frozenset({"w", "b", "r", "y", "g", "o"})


def _color(value: Any) -> str:
    """A color the renderer resolves (it would otherwise fall back to white)."""
    value = cv.string(value)
    if value.strip().lower() in _COLOR_SHORTHANDS:
        return value
    try:
        ImageColor.getrgb(value.strip().lower())
    except ValueError:
        raise vol.Invalid(f"unknown color: {value!r}") from None
    return value


_COLOR_NAMES = ("white", "black", "red", "yellow")


def _led_color(value: Any) -> tuple[int, int, int]:
    """[r, g, b] 0-255, reduced to what the LED can show: each channel on or off."""
    rgb = vol.ExactSequence([cv.byte, cv.byte, cv.byte])(value)
    channels = led_channels((rgb[0], rgb[1], rgb[2]))
    if not any(channels):
        raise vol.Invalid(
            "rgb_color is black once each channel is rounded to on (128 and up) or off: "
            "the LED would show nothing; use a brighter colour"
        )
    return channels


# The LED fields of ble_esl.flash_led and of the `led` option of write / write_guarded.
_LED_FIELDS = {
    vol.Optional("rgb_color", default=(255, 255, 255)): _led_color,
    vol.Optional("interval_ms", default=500): vol.All(
        vol.Coerce(int), vol.Range(min=100, max=65535)
    ),
    vol.Optional("duration_s", default=10): vol.All(vol.Coerce(int), vol.Range(min=1, max=3600)),
}
_LED_SCHEMA = vol.Schema(_LED_FIELDS)


def _led_flash(value: Any) -> LedFlash:
    """The `led` option: `{}` is the defaults (white, 500 ms, 10 s)."""
    if value is None:  # a bare `led:` in YAML
        value = {}
    if not isinstance(value, Mapping):
        raise vol.Invalid("led must be a mapping of rgb_color, interval_ms and duration_s")
    fields = _LED_SCHEMA(dict(value))
    return LedFlash(fields["rgb_color"], fields["interval_ms"], fields["duration_s"])


FLASH_LED_SERVICE_SCHEMA = vol.Schema(
    _LED_FIELDS,
    extra=vol.ALLOW_EXTRA,  # the entity/device/area target
)

# Known keys are validated; anything else (the entity/device/area target and
# keys from older automations) passes through untouched.
WRITE_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("payload"): list,
        vol.Optional("rotate"): vol.All(vol.Coerce(int), vol.In((0, 90, 180, 270))),
        vol.Optional("background"): _color,
        vol.Optional("dry_run"): cv.boolean,
        vol.Optional("led"): _led_flash,
    },
    extra=vol.ALLOW_EXTRA,
)
WRITE_GUARDED_SERVICE_SCHEMA = WRITE_SERVICE_SCHEMA.extend(
    {vol.Optional("debounce_override_ms"): vol.All(vol.Coerce(int), vol.Range(min=0))}
)


#: One attempt: connecting retries for ~40 s on a silent tag, the command itself
#: takes about a second.
LED_ATTEMPT_TIMEOUT_S = 90.0
LED_ATTEMPTS = 2


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the domain services (once per HA instance).

    Admin only: the payload can make dlimg read local image files and fetch
    URLs, and the result is exposed through the preview image entities.
    Automations run without a user context and are unaffected.
    """
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_WRITE,
        partial(_async_write, hass),
        schema=WRITE_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_WRITE_GUARDED,
        partial(_async_write_guarded, hass),
        schema=WRITE_GUARDED_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    # Not admin only: it takes no payload, only a colour and two numbers, and a
    # flashing LED is harmless (a "find my tag" button for any user).
    hass.services.async_register(
        DOMAIN,
        SERVICE_FLASH_LED,
        partial(_async_flash_led, hass),
        schema=FLASH_LED_SERVICE_SCHEMA,
    )


# ── Target resolution ────────────────────────────────────────────────────


async def async_targeted_entries(
    hass: HomeAssistant, service: ServiceCall
) -> list[BleEslConfigEntry]:
    """Resolve a service call's target (entity/device/area/floor/label) to
    the loaded BLE ESL config entries it refers to."""
    entry_ids = await async_extract_config_entry_ids(service)
    # Ids the helper returns for devices/entities of *other* integrations, or
    # targets not in the registries at all, are simply absent here: that is
    # HA's standard target contract (a call is not an error because one of
    # several targets is unknown), so only an all-miss is reported.
    loaded = {entry.entry_id: entry for entry in hass.config_entries.async_loaded_entries(DOMAIN)}
    targets = [loaded[entry_id] for entry_id in sorted(entry_ids) if entry_id in loaded]
    if not targets:
        raise HomeAssistantError(
            "No loaded BLE ESL device matches the service target; "
            "target a BLE ESL device, one of its entities, or its area/label."
        )
    return targets


# ── Outcomes (service response data) ────────────────────────────────────


WriteStatus = Literal[
    "written",
    "failed",
    "scheduled",
    "duplicate",
    "locked",
    "preview",
    "dropped",
]
# The three a guard can return. The rest are produced by the write itself.
_Decline = Literal["locked", "dropped", "duplicate"]


@dataclass
class WriteOutcome:
    """What happened to one target, reported in the service response.

    status:  written    the image is on the tag
             failed     every attempt failed (see error / attempts)
             scheduled  write_guarded: debounced, will run after `delay_ms`;
                        what happens then is not part of the response
             duplicate  write_guarded: unchanged image, not sent
             locked     write_guarded: the write-lock switch is on, not sent
             preview    dry_run: rendered only
             dropped    superseded or unloaded before reaching the BLE lock
    """

    status: WriteStatus
    error: str | None = None
    attempts: int | None = None
    duration_s: float | None = None
    delay_ms: int | None = None
    timing: dict[str, float | int | bool | str] | None = None
    led: Literal["flashed", "failed", "unsupported"] | None = None
    """Only when the write asked for an LED flash (`led`): "flashed", "failed" (the image
    is on the tag all the same, see `led_error`) or "unsupported" (the tag has no LED)."""
    led_error: str | None = None

    def as_response(self) -> dict[str, Any]:
        return {k: v for k, v in dataclasses.asdict(self).items() if v is not None}


class WriteFailed(HomeAssistantError):
    """A write failed after its retries; carries the outcome for the response."""

    def __init__(self, address: str, outcome: WriteOutcome) -> None:
        super().__init__(
            f"Failed to write to {address} after {outcome.attempts} attempts: {outcome.error}"
        )
        self.outcome = outcome


async def _for_each_target(
    hass: HomeAssistant,
    service: ServiceCall,
    handler: Callable[[BleEslConfigEntry], Awaitable[WriteOutcome]],
) -> ServiceResponse:
    """Run handler for every targeted entry, continuing past failures.

    Handlers run concurrently: each renders and starts its encode right
    away and then queues on the BLE lock, which transfers to one tag at a
    time, so later tags encode while an earlier one is transferring. (The
    render step awaits before the lock, so the transfer order is the order
    renders finish, not necessarily the target order.)

    Without a requested response, write failures are collected and raised
    together at the end (one unreachable tag does not prevent the others
    from being written). With `response_variable`, failures are reported
    per target in the response instead of raising, so an automation can
    branch on them. Programming errors always raise.
    """
    targets = await async_targeted_entries(hass, service)
    device_ids = [entry.runtime_data.device_id for entry in targets]
    results = await asyncio.gather(*(handler(entry) for entry in targets), return_exceptions=True)

    outcomes: dict[str, WriteOutcome] = {}
    errors: list[str] = []
    unexpected: list[BaseException] = []
    for device_id, result in zip(device_ids, results, strict=True):
        if isinstance(result, WriteOutcome):
            outcomes[device_id] = result
        elif isinstance(result, WriteFailed):
            outcomes[device_id] = result.outcome
            errors.append(str(result))
        elif isinstance(result, HomeAssistantError):
            outcomes[device_id] = WriteOutcome("failed", error=str(result))
            errors.append(str(result))
        else:
            unexpected.append(result)
    if unexpected:
        # A programming error keeps its traceback; the other tags' write
        # failures are attached so they are not lost from the report.
        if errors:
            unexpected[0].add_note("Other targets failed: " + "; ".join(errors))
        raise unexpected[0]
    if errors and not service.return_response:
        raise HomeAssistantError("; ".join(errors))
    if not service.return_response:
        return None
    return {device_id: outcome.as_response() for device_id, outcome in outcomes.items()}


# ── Write job ────────────────────────────────────────────────────────────


@dataclass
class WriteJob:
    """One rendered image bound for one tag, with the options in force."""

    data: BleEslRuntimeData
    """The entry's runtime data, captured rather than re-read from the entry:
    HA drops entry.runtime_data on unload while a background (debounced)
    write may still be finishing."""
    lifecycle_generation: int
    """Runtime generation captured at render time; unload invalidates queued jobs."""
    request_generation: int | None
    """Request order for guarded service writes; older renders are discarded."""
    preset: DevicePreset
    image: Image.Image
    image_png: bytes
    max_retries: int
    prevent_duplicate_send: bool = False
    respect_write_lock: bool = False
    """write_guarded only: the Write Lock switch stops this job. A plain
    ble_esl.write always sends, so it leaves this False."""
    generation: int | None = None
    """Set for debounced writes; compared under the lock (see run_ble_write)."""
    led: LedFlash | None = None
    """Flash the LED in the write's own connection once the image is on the tag.
    A debounced write runs its own call's value (the last call wins, like its payload)."""
    prepared: Future[Any] | None = field(default=None, repr=False)
    """The encode future, started before queueing on the BLE lock."""

    @property
    def address(self) -> str:
        return self.data.address


async def build_write_job(
    hass: HomeAssistant,
    entry: BleEslConfigEntry,
    service: ServiceCall,
    *,
    request_generation: int | None = None,
    preview_generation: int | None = None,
) -> WriteJob:
    """Render the payload for `entry` and collect the write options.

    The BLE device handle is deliberately not resolved here: it is looked up
    right before each attempt in execute_write, so an unavailable tag goes
    through the same retry/failure path for both services and a debounced
    write never uses a stale handle.
    """
    return await build_write_job_from_data(
        hass,
        entry,
        service.data,
        request_generation=request_generation,
        preview_generation=preview_generation,
    )


async def build_write_job_from_data(
    hass: HomeAssistant,
    entry: BleEslConfigEntry,
    service_data: Mapping[str, Any],
    *,
    image: Image.Image | None = None,
    request_generation: int | None = None,
    preview_generation: int | None = None,
    untrusted: bool = False,
) -> WriteJob:
    """Render data supplied by a service, the visual designer or the LLM API.

    `untrusted` renders a payload a language model wrote: no local image files,
    only public https hosts, smaller images, drawn in a limited child process
    (see untrusted_render and `imagespec.untrusted`).
    """
    data = entry.runtime_data
    lifecycle_generation = data.lifecycle_generation
    if preview_generation is None:
        preview_generation = request_generation
    options = {**entry.data, **entry.options}
    protocol = data.protocol

    preset = resolve_preset(
        hass, protocol, data.address, options.get(CONF_MODEL, DEFAULT_MODEL)
    ).preset
    data.preset = preset
    data.parser.set_preset(preset)

    if image is None and "design" in service_data:
        _note_legacy_design(hass, entry)
        # Releases before 1.8 did not keep the action's background in step with the
        # design's, and drew the design's: that colour stays what the tag shows.
        design = service_data["design"]
        if isinstance(design, dict) and design.get("background") in _COLOR_NAMES:
            service_data = {**service_data, "background": design["background"]}

    if image is None and untrusted:
        # In a child process with memory and time limits, one at a time.
        image = await render_untrusted(
            hass,
            preset,
            repair_yaml11_keys(service_data.get("payload", "")),
            rotate=service_data.get("rotate", 0),
            background=service_data.get("background", "white"),
        )
    elif image is None:
        image = await hass.async_add_executor_job(
            partial(
                render_image,
                hass,
                preset,
                repair_yaml11_keys(service_data.get("payload", "")),
                rotate=service_data.get("rotate", 0),
                background=service_data.get("background", "white"),
            )
        )
    image_png = await hass.async_add_executor_job(encode_png, image)
    if lifecycle_generation == data.lifecycle_generation and (
        preview_generation is None or preview_generation == data.request_generation
    ):
        data.preview_coordinator.async_set_updated_data(image_png)
        data.image_store.set_preview(image_png, now())

    return WriteJob(
        data=data,
        lifecycle_generation=lifecycle_generation,
        request_generation=request_generation,
        preset=preset,
        image=image,
        image_png=image_png,
        max_retries=int(options.get(CONF_RETRY_COUNT, DEFAULT_RETRY_COUNT)),
        led=service_data.get("led"),
    )


# ── Execution ────────────────────────────────────────────────────────────


async def _update_duration_loop(data: BleEslRuntimeData) -> None:
    """Background task to update the duration sensor every second during a write."""
    while True:
        if data.start_time is not None:
            elapsed = round(time.monotonic() - data.start_time, 1)
            data.duration_coordinator.async_set_updated_data(elapsed)
        await asyncio.sleep(1)


def _likely_cause(failure: Failure, protocol_id: str) -> str | None:
    """The tag's own reading of a failure, or None for blesession's generic one.

    Keyed on where the attempt died (`stage`, blesession's primary
    vocabulary), the error (its type, and the device's `code` where it has
    one; the text only for the protocols' own errors that have neither) and the
    protocol. The generic sentences
    (no radio sees the tag, the link never came up, a weak signal) come
    from the library; only what is specific to these tags lives here.
    """
    stage, error, exc, facts = failure.stage, failure.error, failure.exc, failure.facts
    err = error.lower()
    if isinstance(exc, SessionDropped | GattMismatch | WriteTimeout):
        # A link that went away mid-session (blesession ends the wait the
        # moment it does), a tag that lacks the GATT profile, or a write that
        # never returned (a WriteTimeout is a NotificationTimeout: tested
        # first so it does not read as a silent tag): nothing about the
        # protocol reads any of them better than the generic sentences.
        return None
    no_reply = isinstance(exc, NotificationTimeout)
    where = placement(facts, noun="tag")
    if stage == stages.AUTH:
        if isinstance(exc, NotificationTimeout) and exc.step == "START":
            return (
                "The tag did not answer START after connecting (not ready yet); usually transient."
            )
        if no_reply:
            return None
        if isinstance(exc, DeviceError) and exc.code == ERROR_UNLOCK_FAILED:
            return "The tag rejected authentication: not a WOLINK tag, or different firmware."
        return "The tag answered the handshake unexpectedly; the protocol or model may not match."
    if stage == stages.TRANSFER:
        if "stalled" in err:
            return f"The tag kept asking for the same part: a marginal link.{where}"
        if no_reply:
            return None
        if "unexpected" in err:
            return "Unexpected reply mid-transfer; the protocol or model may not match this tag."
        return f"The transfer failed: {error or 'unknown error'}.{where}"
    if stage == stages.FINISH:
        # What the tag was expected to say depends on the protocol.
        if isinstance(exc, DeviceError) and exc.code is not None:
            return f"The tag reported an error after the transfer: {error}."
        if protocol_id == "xte":
            if no_reply:
                return f"The tag took the image but did not acknowledge the end command.{where}"
            return f"The end of the transfer failed: {error or 'unknown error'}."
        if no_reply:
            return (
                "The tag took the image but did not report the refresh done in time: "
                "a slow panel (cold, large) or a tag-side error."
            )
        return f"The completion wait failed: {error or 'unknown error'}."
    return None


def _report(hass: HomeAssistant, job: WriteJob, attempt: Attempt[WriteResult]) -> dict[str, Any]:
    """The breakdown of one attempt, as the Write Duration / Last Failure
    Time attributes, the diagnostics download and the service response show it."""
    protocol_id = job.data.protocol.id
    return report_attempt(
        attempt,
        operation="write",
        facts=radio_facts(hass, job.address, attempt.trace.link),
        cause=lambda failure: _likely_cause(failure, protocol_id),
        noun="tag",
        attempts=job.max_retries,
    )


def _locked(job: WriteJob) -> _Decline | None:
    """The write-lock switch is on and this is a guarded write."""
    if not (job.respect_write_lock and job.data.write_lock):
        return None
    _LOGGER.info("Write lock active for %s — skipping BLE write", job.address)
    return "locked"


def _dropped(job: WriteJob) -> _Decline | None:
    """A superseded debounce or unloaded-entry write waiting on the BLE lock."""
    if job.lifecycle_generation != job.data.lifecycle_generation:
        _LOGGER.debug("Write for unloaded entry %s dropped", job.address)
        return "dropped"
    if job.request_generation is not None and job.request_generation != job.data.request_generation:
        _LOGGER.debug("Superseded guarded write for %s dropped", job.address)
        return "dropped"
    if job.generation is not None and job.generation != job.data.write_generation:
        _LOGGER.debug("Superseded debounced write for %s dropped", job.address)
        return "dropped"
    return None


def _duplicate(job: WriteJob) -> _Decline | None:
    """The same payload was already written."""
    if not (job.prevent_duplicate_send and job.image_png == job.data.last_image_data):
        return None
    _LOGGER.info("Skipping duplicate image for %s", job.address)
    return "duplicate"


def _guard(job: WriteJob) -> _Decline | None:
    """Checks that can change while a write waits, run under the BLE lock before every attempt.

    The lock is first because it can flip during the wait (it only applies to
    write_guarded jobs; a plain ble_esl.write is never locked out), then a
    superseded write, which applies to both actions, then a duplicate of a
    write that finished ahead of this one (guarded only).
    The status is what blesession stores as `skipped`, so it stays a plain
    string for the entity attributes and the diagnostics download.
    """
    return _locked(job) or _dropped(job) or _duplicate(job)


async def _attempt(
    hass: HomeAssistant, job: WriteJob, attempt: Attempt[WriteResult]
) -> WriteResult:
    """One BLE attempt: resolve the handle and write; every failure raises."""
    address = job.address
    assert job.prepared is not None, "run_ble_write() schedules the encode"
    # Resolve the handle fresh each attempt: the one seen at service call
    # time may be stale after a debounce delay or a retry sleep. A tag no
    # radio sees raises Unreachable, so it reaches the report with a stage
    # and a likely cause like any other failure.
    ble_device = ble_device_or_raise(hass, address)
    # Packets are paced more only after an attempt that failed *while
    # transferring*: that is what a marginal link looks like. A failure to
    # connect or to get through the handshake is retried at full speed.
    pacing_s = RETRY_BACKOFF_S * attempt.state.get("transfer_failures", 0)
    if pacing_s:
        attempt.trace.note(pacing_s=pacing_s)
    # The encode was started before the BLE lock was taken; the protocol
    # awaits it once the link is up, and a retry awaits the same future
    # again instead of re-encoding.
    # Only passed when asked for, so a stub or protocol that knows nothing of it is unaffected.
    extra = {"led": job.led} if job.led is not None else {}
    return await job.data.protocol.write_prepared(
        ble_device,
        job.preset,
        job.prepared,
        pacing_s=pacing_s,
        trace=attempt.trace,
        **extra,
    )


def _retry(attempt: Attempt[WriteResult]) -> bool:
    """Whether a failed attempt deserves another; also books the pacing."""
    if not default_retry_if(attempt):
        # A timed-out attempt is a dead transport (a proxy gone mid-write);
        # another 10 minutes on the same path helps nobody, and the next
        # automation run is the real retry. An error that says it is final
        # (`retryable = False`) is the other case: a protocol that declined
        # the tag or preset (WriteRefused), or a tag that lacks the GATT
        # profile (GattMismatch); nothing about a retry changes either.
        return False
    if attempt.failed_stage == stages.TRANSFER:
        attempt.state["transfer_failures"] = attempt.state.get("transfer_failures", 0) + 1
    return True


def track_reports(data: BleEslRuntimeData) -> None:
    """Publish what `data.reports` records to the sensors that show it.

    What counts as a failed write is `BleEslRuntimeData.reports`' rule; the
    coordinators only carry `failures` / `last_failure_at` to the Failure
    Count and Last Failure Time entities.

    A write a guard declined on arrival (no attempt ran, so `start_time` was
    never set and nothing touched the duration sensor) wakes the Write
    Duration entity once with the value it already has: it rewrites its
    attributes only when its coordinator fires, and `async_set_updated_data`
    notifies whether or not the value changed. The `skipped` report then
    reaches the entity instead of sitting in `reports.last`, where only the
    diagnostics download would find it. The state stays the last real
    write's duration; nothing was written now. A write that did start
    publishes its outcome from execute_write's `finally`.
    """
    reports = data.reports

    def publish() -> None:
        kind = reports.last_kind
        if kind == "failure":
            data.failure_coordinator.async_set_updated_data(reports.failures)
            data.last_failure_coordinator.async_set_updated_data(reports.last_failure_at)
        elif kind == "skipped" and data.start_time is None:
            duration = data.duration_coordinator
            duration.async_set_updated_data(duration.data)

    # Lives as long as the runtime data; nothing outlives it to remove it.
    reports.add_listener(publish)


async def execute_write(hass: HomeAssistant, job: WriteJob) -> WriteOutcome:
    """Write with retries, tracking duration/connectivity and the result sensors.

    Two locks: the tag's own `write_serial` for the whole write, so two
    writes to one tag never interleave their attempts and sensor state, and
    the domain-wide BLE lock for **one attempt at a time** (blesession's
    run_attempts). Between attempts (the retry pause, or after an attempt
    hit its bound) the BLE lock is free, so a tag that is failing does not
    hold up every other tag for its whole retry sequence.

    Returns the "written" outcome (or a guard's outcome); raises WriteFailed
    after the last failed attempt (a HomeAssistantError carrying the
    "failed" outcome).
    """
    data = job.data
    address = job.address
    ble_lock: Lock = hass.data[DATA_LOCK]
    started = False
    duration_task: asyncio.Task[None] | None = None

    async def guard() -> str | None:
        """Under the BLE lock, before each attempt: the guards, then the
        duration / connectivity sensors on the first attempt that runs."""
        nonlocal started, duration_task
        if (skipped := _guard(job)) is not None:
            return skipped
        if not started:
            started = True
            data.start_time = time.monotonic()
            data.duration_coordinator.async_set_updated_data(0.0)
            data.connectivity_coordinator.async_set_updated_data(True)
            duration_task = asyncio.create_task(_update_duration_loop(data))
        return None

    def on_attempt(attempt: Attempt[WriteResult]) -> None:
        # Every attempt is recorded (with whatever the protocol timed) so the
        # Write Duration sensor's attributes always describe the last one —
        # including an attempt a guard declined, which reports as
        # `success: false` with `skipped: locked` / `duplicate` / `dropped`
        # and so says why nothing was sent. Which slot and count it lands in
        # is BleEslRuntimeData.reports' rule.
        try:
            report = _report(hass, job, attempt)
        except Exception:
            # A report that cannot be built must not end the write: file the
            # minimal one, which keeps whether the attempt is retried or was
            # declined, so it is still counted (or not) the same way.
            _LOGGER.exception("Could not build the write report for %s", address)
            report = fallback_report("write", attempt=attempt)
        data.reports.record(report)
        _LOGGER.debug("Write to %s timing: %s", address, report)
        if attempt.error is not None:
            # Not `attempt.ok`: a declined attempt is not a failure, and the
            # guard has already said why it was skipped. An attempt a retry
            # follows is routine on BLE; only the one that ends the write warns.
            _LOGGER.log(
                logging.DEBUG if attempt.retrying else logging.WARNING,
                "Write failed to %s (attempt %d/%d): %s",
                address,
                attempt.number,
                job.max_retries,
                attempt.error,
            )

    async with data.write_serial:
        try:
            last = await run_attempts(
                partial(_attempt, hass, job),
                lock=ble_lock,
                max_attempts=job.max_retries,
                attempt_timeout_s=ATTEMPT_TIMEOUT_S,
                pause_s=1.0,
                retry_if=_retry,
                guard=guard,
                on_attempt=on_attempt,
                stage_map=STAGE_MAP,
                name=f"write to {address}",
            )
            if last.skipped is not None:
                # blesession types `skipped` as Any. The guard only returns _Decline.
                return WriteOutcome(cast(_Decline, last.skipped))
            # Not copied: `as_response` deep-copies it (dataclasses.asdict), so
            # nothing a caller does to the response reaches the reports.
            timing = data.reports.last
            if last.ok:
                result = last.result
                assert result is not None
                if job.lifecycle_generation != data.lifecycle_generation:
                    # The tag may have accepted this image, but unload has
                    # already invalidated this runtime and its persisted
                    # last-image record. Do not repopulate stale state.
                    return WriteOutcome(
                        "written",
                        attempts=last.number,
                        duration_s=round(time.monotonic() - data.start_time, 2),
                        timing=timing,
                        led=result.led,
                        led_error=result.led_error,
                    )
                # Session-based protocols (e.g. easyTag) report battery/temp
                # in the write result; others update passively from adverts.
                if result.battery_mv is not None:
                    data.battery_coordinator.async_set_updated_data(result.battery_mv / 1000.0)
                if result.temperature_c is not None:
                    data.temperature_coordinator.async_set_updated_data(result.temperature_c)
                data.image_coordinator.async_set_updated_data(job.image_png)
                # Only a successful write counts for duplicate detection; a
                # failed or locked-out write must not suppress a retry of
                # the same payload.
                data.last_image_data = job.image_png
                data.image_store.set_written(job.image_png, now())
                return WriteOutcome(
                    "written",
                    attempts=last.number,
                    duration_s=round(time.monotonic() - data.start_time, 2),
                    timing=timing,
                    led=result.led,
                    led_error=result.led_error,
                )

            assert last.error is not None
            raise WriteFailed(
                address,
                WriteOutcome(
                    "failed",
                    error=str(last.error) or type(last.error).__name__,
                    attempts=last.number,
                    duration_s=round(time.monotonic() - data.start_time, 2),
                    timing=timing,
                ),
            )
        finally:
            if started:
                assert duration_task is not None
                duration_task.cancel()
                try:
                    # Not `await duration_task`: its CancelledError would have
                    # to be suppressed, which would also swallow a cancellation
                    # of this task. wait() raises only for the latter.
                    await asyncio.wait([duration_task])
                finally:
                    if data.start_time is not None:
                        data.duration_coordinator.async_set_updated_data(
                            round(time.monotonic() - data.start_time, 2)
                        )
                    data.start_time = None
                    data.connectivity_coordinator.async_set_updated_data(False)


async def run_ble_write(hass: HomeAssistant, job: WriteJob) -> WriteOutcome:
    """Encode, then write.

    The encode runs once per write, in HA's executor, *before* queueing on
    the locks: tags waiting their turn encode while another transfers, and
    the CPU-bound work never runs on the event loop. The protocol awaits the
    future only once its link is up (overlapping connect), and every retry
    attempt reuses the same result.
    """
    data = job.data
    prepared = hass.async_add_executor_job(
        data.protocol.prepare_image, job.preset, job.image, data.address
    )
    job.prepared = prepared
    try:
        return await execute_write(hass, job)
    finally:
        # Skipped or failed before the encode was awaited: drop it without
        # a "Future exception was never retrieved" warning.
        if not prepared.done():
            prepared.cancel()
        elif not prepared.cancelled():
            prepared.exception()


# ── Debounce ─────────────────────────────────────────────────────────────


@callback
def cancel_pending_write(data: BleEslRuntimeData) -> None:
    """Cancel a pending debounced write (new request or immediate path).

    Bumping the generation also invalidates a debounced write whose timer
    has already fired but which is still waiting for the BLE lock, so a
    cancelled payload is never sent after a newer one was requested.
    """
    data.write_generation += 1
    if data.pending_write_cancel is not None:
        data.pending_write_cancel()
        data.pending_write_cancel = None


@callback
def schedule_debounced_write(hass: HomeAssistant, job: WriteJob, delay_s: float) -> None:
    """(Re)schedule a write to run `delay_s` after this call.

    Any pending write for the entry is cancelled first, so repeated calls
    collapse into one write carrying the last payload, sent once requests
    have been quiet for the debounce delay (trailing edge). The write runs
    as a background task; the service call itself returns immediately.
    """
    data = job.data
    address = job.address
    cancel_pending_write(data)
    job.generation = data.write_generation

    async def _run() -> None:
        try:
            await run_ble_write(hass, job)
        except HomeAssistantError as err:
            # No service caller to propagate to; the failure sensors are
            # already updated by execute_write.
            _LOGGER.error("Debounced write to %s failed: %s", address, err)

    @callback
    def _fire(_now: datetime) -> None:
        data.pending_write_cancel = None
        hass.async_create_background_task(_run(), name=f"ble_esl debounced write {address}")

    data.pending_write_cancel = async_call_later(hass, delay_s, _fire)


# ── Service handlers ─────────────────────────────────────────────────────


async def async_write_entry(
    hass: HomeAssistant,
    entry: BleEslConfigEntry,
    data: Mapping[str, Any],
    *,
    untrusted: bool = False,
) -> WriteOutcome:
    """One tag's share of ble_esl.write: always send (unless dry_run).

    Ignores the Write Lock, duplicate prevention and debounce; cancels pending
    guarded work. Shared by the service and the LLM API. A failed write raises
    WriteFailed.
    """
    dry_run = data.get("dry_run", False)
    tag = entry.runtime_data
    preview_generation: int | None = None
    if not dry_run:
        # A newer physical write supersedes guarded work still rendering,
        # without making concurrent plain writes cancel one another.
        tag.request_generation += 1
        preview_generation = tag.request_generation
        cancel_pending_write(tag)
    job = await build_write_job_from_data(
        hass, entry, data, preview_generation=preview_generation, untrusted=untrusted
    )
    if dry_run:
        return WriteOutcome("preview")
    return await run_ble_write(hass, job)


async def _async_write(hass: HomeAssistant, service: ServiceCall) -> ServiceResponse:
    """ble_esl.write: always send (unless dry_run)."""

    async def handle(entry: BleEslConfigEntry) -> WriteOutcome:
        return await async_write_entry(hass, entry, service.data)

    return await _for_each_target(hass, service, handle)


async def async_write_guarded_entry(
    hass: HomeAssistant,
    entry: BleEslConfigEntry,
    data: Mapping[str, Any],
    *,
    untrusted: bool = False,
    debounce_ms: int | None = None,
) -> WriteOutcome:
    """One tag's share of ble_esl.write_guarded: duplicate guard, write lock, debounce, send.

    `data` holds `payload`, `rotate`, `background` and `dry_run` as the service
    takes them. `debounce_ms` replaces the entry's Debounce Delay (the service's
    `debounce_override_ms`); 0 sends now and returns the real result. Shared by
    the service and the LLM API so both behave the same. A failed write raises
    WriteFailed.
    """
    dry_run = data.get("dry_run", False)
    tag = entry.runtime_data
    request_generation: int | None = None
    if not dry_run:
        tag.request_generation += 1
        request_generation = tag.request_generation
        # Invalidate a previous debounce as soon as this request arrives,
        # even if its render takes longer than the old timer.
        cancel_pending_write(tag)
    job = await build_write_job_from_data(
        hass,
        entry,
        data,
        request_generation=request_generation,
        preview_generation=request_generation,
        untrusted=untrusted,
    )
    options = {**entry.data, **entry.options}
    job.prevent_duplicate_send = bool(
        options.get(CONF_PREVENT_DUPLICATE_SEND, DEFAULT_PREVENT_DUPLICATE_SEND)
    )
    # Also checked again under the BLE lock, so a lock turned on while a
    # debounced write waits still stops it.
    job.respect_write_lock = True

    if dry_run:
        # Preview only (README): leaves duplicate detection untouched.
        return WriteOutcome("preview")
    if (status := _dropped(job)) is not None:
        return WriteOutcome(status)
    if (status := _duplicate(job)) is not None:
        # A request for the already displayed image supersedes any
        # different payload that is still waiting to be sent.
        return WriteOutcome(status)
    if (status := _locked(job)) is not None:
        return WriteOutcome(status)

    if debounce_ms is None:
        debounce_ms = int(options.get(CONF_DEBOUNCE_MS, DEFAULT_DEBOUNCE_MS))
    if debounce_ms > 0:
        if tag.pending_write_cancel is not None:
            _LOGGER.info(
                "Cancelled pending write for %s, rescheduled with %dms delay",
                job.address,
                debounce_ms,
            )
        schedule_debounced_write(hass, job, debounce_ms / 1000.0)
        return WriteOutcome("scheduled", delay_ms=debounce_ms)
    cancel_pending_write(tag)
    return await run_ble_write(hass, job)


async def _async_write_guarded(hass: HomeAssistant, service: ServiceCall) -> ServiceResponse:
    """ble_esl.write_guarded: duplicate guard, write lock, debounce, then send."""
    debounce_override = service.data.get("debounce_override_ms")
    debounce_ms = None if debounce_override is None else int(debounce_override)

    async def handle(entry: BleEslConfigEntry) -> WriteOutcome:
        return await async_write_guarded_entry(hass, entry, service.data, debounce_ms=debounce_ms)

    return await _for_each_target(hass, service, handle)


# ── Flash LED ────────────────────────────────────────────────────────────


def _entry_preset(hass: HomeAssistant, entry: BleEslConfigEntry) -> DevicePreset:
    """The model the tag is written as (the configured one, refined by its advertisement)."""
    data = entry.runtime_data
    options = {**entry.data, **entry.options}
    return resolve_preset(
        hass, data.protocol, data.address, options.get(CONF_MODEL, DEFAULT_MODEL)
    ).preset


def _has_led(hass: HomeAssistant, entry: BleEslConfigEntry) -> bool:
    return entry.runtime_data.protocol.has_led(_entry_preset(hass, entry))


async def _flash_entry(
    hass: HomeAssistant,
    entry: BleEslConfigEntry,
    rgb: tuple[int, int, int],
    interval_ms: int,
    duration_s: int,
) -> None:
    """Flash one tag's LED; raises HomeAssistantError when every attempt failed.

    Takes the tag's `write_serial` and the BLE lock (one attempt at a time) so
    it never interleaves with an image write, but is otherwise no write: no
    report, no sensor, no write guard. A tag unloaded while this waits for
    its turn is left alone.
    """
    data = entry.runtime_data
    address = data.address
    generation = data.lifecycle_generation
    ble_lock: Lock = hass.data[DATA_LOCK]
    preset = _entry_preset(hass, entry)

    async def attempt(attempt: Attempt[None]) -> None:
        # Fresh handle each attempt, as the write does.
        ble_device = ble_device_or_raise(hass, address)
        await data.protocol.flash_led(
            ble_device,
            preset,
            rgb=rgb,
            interval_ms=interval_ms,
            duration_s=duration_s,
            trace=attempt.trace,
        )

    async def guard() -> str | None:
        return "dropped" if data.lifecycle_generation != generation else None

    async with data.write_serial:
        last = await run_attempts(
            attempt,
            lock=ble_lock,
            max_attempts=LED_ATTEMPTS,
            attempt_timeout_s=LED_ATTEMPT_TIMEOUT_S,
            pause_s=1.0,
            retry_if=default_retry_if,
            guard=guard,
            stage_map=STAGE_MAP,
            name=f"flash LED of {address}",
        )
    if last.skipped is not None or last.ok:
        return
    assert last.error is not None
    reason = str(last.error) or type(last.error).__name__
    tries = f" after {last.number} attempts" if last.number > 1 else ""
    raise HomeAssistantError(f"Failed to flash the LED of {entry.title}{tries}: {reason}")


async def _async_flash_led(hass: HomeAssistant, service: ServiceCall) -> None:
    """ble_esl.flash_led: flash the LED of every targeted tag that has one.

    Targets without LED support are skipped (an error only when none is left),
    as HA's multi-target convention has it. The others flash concurrently (the
    BLE lock still takes one connection at a time); a tag that fails, an
    unreachable one included, does not stop the rest, and the failures are
    raised together at the end.
    """
    targets = await async_targeted_entries(hass, service)
    capable = [entry for entry in targets if _has_led(hass, entry)]
    skipped = [entry.title for entry in targets if entry not in capable]
    if not capable:
        raise HomeAssistantError(
            "Cannot flash the LED of " + ", ".join(skipped) + ": it has no LED support"
        )
    if skipped:
        _LOGGER.debug("flash_led skips tags without an LED: %s", ", ".join(skipped))
    results = await asyncio.gather(
        *(
            _flash_entry(
                hass,
                entry,
                service.data["rgb_color"],
                service.data["interval_ms"],
                service.data["duration_s"],
            )
            for entry in capable
        ),
        return_exceptions=True,
    )
    errors = [str(result) for result in results if isinstance(result, HomeAssistantError)]
    unexpected = [
        r for r in results if isinstance(r, BaseException) and not isinstance(r, HomeAssistantError)
    ]
    if unexpected:
        if errors:
            unexpected[0].add_note("Other targets failed: " + "; ".join(errors))
        raise unexpected[0]
    if errors:
        raise HomeAssistantError("; ".join(errors))
