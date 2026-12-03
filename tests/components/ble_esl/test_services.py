"""ble_esl.write / ble_esl.write_guarded through a real Home Assistant.

Only the protocol's encode/transfer and the renderer are stubbed (see the
`tag_writer` fixture); target resolution, the BLE lock, debounce timers,
retries and the result sensors are the real code paths.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from threading import Event
import time
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from blesession import (
    Attempt,
    AttemptTimedOut,
    DeviceError,
    Failure,
    GattMismatch,
    LinkInfo,
    NotificationTimeout,
    SessionDropped,
    SessionTrace,
    Unreachable,
    WriteTimeout,
    generic_cause,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized, UnknownUser
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
import voluptuous as vol

from custom_components.ble_esl import esl_ble, services as svc
from custom_components.ble_esl.const import (
    CONF_PREVENT_DUPLICATE_SEND,
    CONF_RETRY_COUNT,
    DATA_LOCK,
    DOMAIN,
)
from custom_components.ble_esl.esl_ble.base import (
    STAGE_TRANSFER,
    LedFlash,
    WriteRefused,
    WriteResult,
)
from custom_components.ble_esl.esl_ble.wolink.writer import WolinkError
from custom_components.ble_esl.services import (
    WRITE_GUARDED_SERVICE_SCHEMA,
    WRITE_SERVICE_SCHEMA,
    _likely_cause,
    _retry,
)
from tests.components.ble_esl.bt import register_adapter, register_proxy
from tests.components.ble_esl.conftest import IDENT, device_id_of, setup_entry, wolink_service_info
from tests.components.ble_esl.writes import fail, ok

PAYLOAD = [{"type": "text", "value": "hi", "x": 0, "y": 0}]


def text_payload(value: str) -> list[dict[str, str]]:
    """Build a valid imagespec text element for write-ordering tests."""
    return [{"type": "text", "value": value}]


async def call(hass: HomeAssistant, service: str, target, **data) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"device_id": target, "payload": PAYLOAD, **data}, blocking=True
    )


def sensor(hass: HomeAssistant, key: str, ident: str = IDENT) -> str:
    return hass.states.get(f"sensor.zhsunyco_{ident}_{key}").state


async def advance(hass: HomeAssistant, freezer, seconds: float, *, settle: bool = True) -> None:
    """Move the (frozen) clock `seconds` ahead and fire due timers.

    With `settle`, also wait for debounced writes that fired to finish; pass
    settle=False when the test itself holds the BLE lock they queue on.
    """
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    if settle:
        await debounced_writes_done()


async def debounced_writes_done() -> None:
    """Await the background tasks that fired debounced writes create.

    block_till_done() skips background tasks (and waiting for *all* of them
    would include bluetooth's long-running ones), so wait for ours by name.
    """
    ours = [t for t in asyncio.all_tasks() if t.get_name().startswith("ble_esl debounced write")]
    if ours:
        await asyncio.gather(*ours)


# ── Basics ───────────────────────────────────────────────────────────────


async def test_write_sends_rendered_image_and_updates_image_entity(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    device_id = device_id_of(hass)
    assert hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content").state == "unknown"

    await call(hass, "write", device_id)

    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.sent_image().size == (296, 128)
    assert hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content").state != "unknown"
    report = dict(wolink_entry.runtime_data.reports.last)
    if "last_seen_s" in report:
        assert report.pop("last_seen_s") >= 0
    if "lock_wait_s" in report:
        assert report.pop("lock_wait_s") == 0.0
    radio = {k: report.pop(k) for k in ("via", "via_type", "rssi", "paths") if k in report}
    assert report == {
        "operation": "write",
        "success": True,
        "attempt": 1,
        "attempts": 3,
        "transfer_s": 0.1,
    }
    assert "paths" in radio  # the radio itself is covered by the tests below
    # ...and the Write Duration sensor carries it as attributes for monitoring.
    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert attrs["attempt"] == 1 and attrs["success"] is True and attrs["transfer_s"] == 0.1
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_display_in_sync").state == "on"
    assert sensor(hass, "failure_count") == "0"
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_connectivity").state == "off"


async def test_write_reports_the_radio_it_went_through(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """The Write Duration attributes name the proxy (or adapter) used, the
    tag's RSSI as that radio saw it, and how many radios could reach the tag.

    Without the connected-scanner handle (older habluetooth, or a stubbed
    client) the scanner holding the strongest advertisement is reported.
    """
    proxy = register_proxy(hass, "esp-livingroom", "AA:BB:CC:00:00:01")
    proxy.inject_advertisement(wolink_service_info(rssi=-71))
    await setup_entry(hass, advertise=False)

    await call(hass, "write", device_id_of(hass))

    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert attrs["via"] == "esp-livingroom (AA:BB:CC:00:00:01)"
    assert attrs["via_type"] == "proxy"
    assert attrs["rssi"] == -71
    assert attrs["paths"] == 1
    # No link handle: `via` is only the loudest scanner, and the report says so.
    assert attrs["via_unconfirmed"] is True
    assert attrs["transfer_s"] == 0.1  # the protocol's own stages follow

    # With the handle (newer habluetooth), the scanner actually used wins,
    # even when another radio holds the stronger advertisement.
    other = register_proxy(hass, "esp-kitchen", "AA:BB:CC:00:00:02")
    other.inject_advertisement(wolink_service_info(rssi=-50))
    tag_writer.write_result = ok(transfer=0.1, link=LinkInfo(via=proxy))
    await call(hass, "write", device_id_of(hass))

    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert attrs["via"] == "esp-livingroom (AA:BB:CC:00:00:01)" and attrs["rssi"] == -71
    assert attrs["paths"] == 2
    assert "via_unconfirmed" not in attrs  # the link names the radio it took
    # The radio with the strongest advertisement is named when it is not the one used.
    assert attrs["advertised_via"] == "esp-kitchen (AA:BB:CC:00:00:02)"


async def test_likely_cause_reads_stage_error_and_radio(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """The failure sensors explain a failure in one sentence, using the
    radio situation when it is the likely reason."""
    proxy = register_proxy(hass, "esp-kitchen", "AA:BB:CC:00:00:09")
    proxy.inject_advertisement(wolink_service_info(rssi=-91))
    await setup_entry(hass, options={CONF_RETRY_COUNT: 1}, advertise=False)
    tag_writer.write_result = fail(
        "Transfer stalled: part 3/40 requested 6 times", connect=0.2, handshake=0.3, transfer=4.0
    )

    with pytest.raises(HomeAssistantError):
        await call(hass, "write", device_id_of(hass))

    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert failed["failed_stage"] == "transfer"
    assert failed["likely_cause"] == (
        "The tag kept asking for the same part: a marginal link. "
        "The signal is weak (-91 dBm via esp-kitchen (AA:BB:CC:00:00:09)) "
        "and no other radio reaches the tag — move the tag or add a proxy."
    )

    # No handle at all: nothing was tried, and the sentence says so.
    tag_writer.available = False
    with pytest.raises(HomeAssistantError):
        await call(hass, "write", device_id_of(hass))
    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert failed["failed_stage"] == "unreachable"
    assert failed["likely_cause"].startswith("No radio currently sees the tag")


def _exc_for(error: str | BaseException) -> BaseException:
    """The error blesession would have raised for this text; an exception
    instance is used as given, for the cases that depend on its type."""
    if isinstance(error, BaseException):
        return error
    if "No response" in error:
        return NotificationTimeout(1, step="step", message=error)
    if "link dropped" in error:
        return SessionDropped(error)
    return ConnectionError(error)


@pytest.mark.parametrize(
    ("stage", "error", "via", "protocol", "expected"),
    [
        # A single radio with a fine signal is the normal case: no placement advice.
        (
            "connect",
            "timeout",
            {"rssi": -60, "paths": 1},
            "wolink",
            "The BLE link could not be established.",
        ),
        # A handshake that goes unanswered is not an unexpected answer.
        (
            "auth",
            "No response from device within 5s after command 0x01",
            {},
            "xte",
            "The tag did not answer the handshake: not ready, or the link dropped.",
        ),
        # The PICKSMART START probe, which gives up after N unanswered tries,
        # reads differently from any other unanswered handshake step.
        (
            "auth",
            NotificationTimeout(
                0.4,
                step="START",
                message="No response from tag to START",  # the type decides, not "probes"
            ),
            {},
            "picksmart",
            "The tag did not answer START after connecting (not ready yet); usually transient.",
        ),
        # A GATT profile that is not the protocol's is blesession's own sentence.
        (
            "session",
            GattMismatch("ETAG service 0000ffe0 is missing"),
            {},
            "etag",
            "Connected, but the tag does not expose the GATT service or "
            "characteristic the protocol needs (or its write size is too small): "
            "another model or firmware, or a link that has not negotiated its MTU.",
        ),
        (
            "auth",
            GattMismatch("ETAG service 0000ffe0 is missing"),
            {},
            "etag",
            "Connected, but the tag does not expose the GATT service or "
            "characteristic the protocol needs (or its write size is too small): "
            "another model or firmware, or a link that has not negotiated its MTU.",
        ),
        (
            "auth",
            WolinkError(5),
            {},
            "wolink",
            "The tag rejected authentication: not a WOLINK tag, or different firmware.",
        ),
        # The completion wait is the panel on WOLINK/easyTag, the end-command ack on XTE.
        (
            "finish",
            "No response from device within 30s after refresh",
            {},
            "wolink",
            "The tag took the image but did not report the refresh done in time: "
            "a slow panel (cold, large) or a tag-side error.",
        ),
        (
            "finish",
            "No response from device within 5s after command 0x04",
            {},
            "xte",
            "The tag took the image but did not acknowledge the end command.",
        ),
        (
            "finish",
            WolinkError(2),
            {},
            "wolink",
            "The tag reported an error after the transfer: device error 2: epd write error.",
        ),
        # A write that never returned is blesession's `write_timeout`, not a
        # silent tag, even though a WriteTimeout is a NotificationTimeout.
        (
            "finish",
            WriteTimeout(10, step="command 0x04"),
            {},
            "xte",
            "A write to the tag did not complete in time: the adapter or proxy "
            "stopped taking data (wedged, busy, or gone).",
        ),
        # Wherever it happens, a write that never returned is not a silent tag.
        (
            "auth",
            WriteTimeout(10, step="START"),
            {},
            "picksmart",
            "A write to the tag did not complete in time: the adapter or proxy "
            "stopped taking data (wedged, busy, or gone).",
        ),
        (
            "transfer",
            WriteTimeout(10, step="upload"),
            {},
            "wolink",
            "A write to the tag did not complete in time: the adapter or proxy "
            "stopped taking data (wedged, busy, or gone).",
        ),
        # A device error without a code is not "the tag reported an error code".
        (
            "finish",
            DeviceError("Truncated XTE response"),
            {},
            "xte",
            "The end of the transfer failed: Truncated XTE response.",
        ),
        # A link that went away mid-session is blesession's `link_lost`, not
        # a protocol failure: no per-stage reading of ours improves on it.
        (
            "transfer",
            "The link dropped while waiting for part 12",
            {},
            "wolink",
            "The link to the tag went away mid-session: out of range, powered "
            "down, or the adapter / proxy reset.",
        ),
        (
            "finish",
            "The link dropped while waiting for refresh",
            {},
            "xte",
            "The link to the tag went away mid-session: out of range, powered "
            "down, or the adapter / proxy reset.",
        ),
    ],
)
def test_likely_cause_wording(stage, error, via, protocol, expected) -> None:
    """The tag's own sentences first; blesession's generic ones where it has none."""
    exc = _exc_for(error)
    error = str(exc)
    sentence = _likely_cause(Failure(stage, None, error, exc, via), protocol)
    if sentence is None:
        sentence = generic_cause(stage, error, via, exc=exc, noun="tag")
    assert sentence == expected


async def test_write_reports_a_local_adapter(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """A tag reached through the host's own adapter is reported as such."""
    hci0 = register_adapter(hass, "hci0", "00:1A:7D:DA:71:13")
    hci0.inject_advertisement(wolink_service_info(rssi=-58))
    await setup_entry(hass, advertise=False)

    await call(hass, "write", device_id_of(hass))

    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert attrs["via"] == "hci0 (00:1A:7D:DA:71:13)"
    assert attrs["via_type"] == "adapter"
    assert attrs["rssi"] == -58
    assert attrs["paths"] == 1


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_services_reject_non_admin_users(
    hass: HomeAssistant, wolink_entry, tag_writer, hass_read_only_user, service: str, dry_run: bool
) -> None:
    """dlimg reads local files and URLs, so a non-admin must not reach the renderer."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": device_id_of(hass), "payload": PAYLOAD, "dry_run": dry_run},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )

    assert tag_writer.write_prepared.await_count == 0
    assert hass.states.get(f"image.zhsunyco_{IDENT}_preview_content").state == "unknown"
    assert hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content").state == "unknown"


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_services_accept_admin_users(
    hass: HomeAssistant, wolink_entry, tag_writer, hass_admin_user, service: str
) -> None:
    await hass.services.async_call(
        DOMAIN,
        service,
        {"device_id": device_id_of(hass), "payload": PAYLOAD, "dry_run": True},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )

    assert hass.states.get(f"image.zhsunyco_{IDENT}_preview_content").state != "unknown"


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_services_accept_calls_without_user_context(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str
) -> None:
    """Automations and scripts started by the system carry no user and keep working."""
    await call(hass, service, device_id_of(hass), dry_run=True)

    assert hass.states.get(f"image.zhsunyco_{IDENT}_preview_content").state != "unknown"


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_services_reject_unknown_user(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str
) -> None:
    with pytest.raises(UnknownUser):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": device_id_of(hass), "payload": PAYLOAD, "dry_run": True},
            blocking=True,
            context=Context(user_id="does-not-exist"),
        )

    assert tag_writer.write_prepared.await_count == 0


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_payload_is_required_for_write_services(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str
) -> None:
    with pytest.raises(Exception, match=r"required key not provided.*payload"):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": device_id_of(hass)},
            blocking=True,
        )

    assert tag_writer.write_prepared.await_count == 0


async def test_empty_payload_list_is_allowed_for_blank_screen(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    response = await respond(hass, "write", device_id_of(hass), payload=[], dry_run=True)

    assert response[device_id_of(hass)] == {"status": "preview"}
    assert tag_writer.write_prepared.await_count == 0


@pytest.mark.parametrize("service", ["write", "write_guarded"])
@pytest.mark.parametrize("payload", [None, False, 0, {}])
async def test_write_services_reject_non_list_payloads(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str, payload
) -> None:
    with pytest.raises(Exception, match="expected list"):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"device_id": device_id_of(hass), "payload": payload},
            blocking=True,
        )

    assert tag_writer.write_prepared.await_count == 0


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("write", {"rotate": 45}),
        ("write", {"rotate": "sideways"}),
        ("write", {"background": "not-a-color"}),
        ("write", {"dry_run": "maybe"}),
        ("write_guarded", {"rotate": 360}),
        ("write_guarded", {"debounce_override_ms": -1}),
        ("write_guarded", {"debounce_override_ms": "soon"}),
    ],
)
async def test_write_services_reject_invalid_options(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str, data: dict
) -> None:
    """Bad values for known keys fail schema validation, before any render."""
    with pytest.raises(vol.Invalid):
        await call(hass, service, device_id_of(hass), **data)

    assert tag_writer.write_prepared.await_count == 0


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_services_coerce_options_and_keep_unknown_keys(
    hass: HomeAssistant, wolink_entry, tag_writer, service: str
) -> None:
    """Strings from templates are coerced; keys the schema does not know still pass."""
    await call(
        hass,
        service,
        device_id_of(hass),
        rotate="90",
        background="#000",
        dry_run="false",
        some_future_key=1,
    )

    assert tag_writer.write_prepared.await_count == 1


async def test_unavailable_handle_counts_as_failed_attempts(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """A missing BLE handle is a failed attempt: retried, counted, raised."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    tag_writer.available = False

    with pytest.raises(HomeAssistantError, match="No connectable radio sees"):
        await call(hass, "write", device_id_of(hass))

    assert tag_writer.write_prepared.await_count == 0
    assert sensor(hass, "failure_count") == "1"
    assert sensor(hass, "last_failure_time") != "unknown"


async def test_ble_handle_resolved_per_attempt(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """The handle is looked up right before each attempt, not at call time."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 2})
    tag_writer.available = False

    async def become_available(*args, **kwargs):
        return WriteResult(success=True)

    tag_writer.write_hook = become_available
    from blesession import attempts as attempts_mod

    async def sleep_then_available(*args, **kwargs):
        tag_writer.available = True

    attempts_mod.sleep.side_effect = sleep_then_available  # the retry pause (already stubbed)

    await call(hass, "write", device_id_of(hass))
    assert tag_writer.write_prepared.await_count == 1
    assert sensor(hass, "failure_count") == "0"


async def test_failed_write_after_retries(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    tag_writer.write_result = fail("boom", connect=0.5)

    with pytest.raises(HomeAssistantError, match="after 3 attempts: boom"):
        await call(hass, "write", device_id_of(hass))

    assert tag_writer.write_prepared.await_count == 3
    assert sensor(hass, "failure_count") == "1"
    assert hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content").state == "unknown"
    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert (attrs["attempt"], attrs["success"], attrs["error"]) == (3, False, "boom")
    assert attrs["failed_stage"] == "connect"  # the stub died in `connect`
    assert attrs["likely_cause"].startswith("The BLE link could not be established.")
    # The failed write's breakdown is also on Last Failure Time...
    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert (failed["attempt"], failed["success"], failed["error"]) == (3, False, "boom")
    assert failed["failed_stage"] == "connect"

    # ...and stays there after a later write succeeds, while Write Duration moves on.
    tag_writer.write_result = ok(transfer=0.1)
    await call(hass, "write", device_id_of(hass))
    assert hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes["success"] is True
    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert (failed["attempt"], failed["success"], failed["error"]) == (3, False, "boom")


async def test_recovered_attempt_is_not_a_write_failure(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """An attempt a retry recovered from does not become the last failure.

    `last_failure` is the write that failed with every retry exhausted, which
    is what the Last Failure Time timestamp beside it records; filing each
    failed attempt would leave the attributes describing an event the state
    does not.
    """
    data = wolink_entry.runtime_data
    calls = 0

    async def hook(ble_device, preset, image, **kwargs):
        nonlocal calls
        calls += 1
        return fail("first try", connect=0.1) if calls == 1 else ok(transfer=0.1)

    tag_writer.write_hook = hook
    await call(hass, "write", device_id_of(hass))

    assert data.reports.last["success"] is True  # attempt 2
    assert data.reports.last_failure is None
    # The attempt a retry recovered from is kept as blesession's `last_retry`.
    retry = data.reports.last_retry
    assert (retry["attempt"], retry["error"], retry["retrying"]) == (1, "first try", True)
    assert data.reports.failures == 0
    assert data.reports.last_failure_at is None
    assert sensor(hass, "failure_count") == "0"
    assert sensor(hass, "last_failure_time") == "unknown"


async def test_failure_count_is_once_per_write_and_time_follows_the_last(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    """Each attempt is recorded, but only the one that ends the write failed
    counts: three failed attempts are one failure, and Last Failure Time is
    blesession's `last_failure_at` for the latest failed write."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    data = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    tag_writer.write_result = fail("boom", connect=0.5)

    with pytest.raises(HomeAssistantError):
        await call(hass, "write", device_id_of(hass))
    first_at = data.reports.last_failure_at
    assert data.reports.failures == 1
    assert sensor(hass, "failure_count") == "1"
    # The timestamp state is published to the second.
    assert dt_util.parse_datetime(sensor(hass, "last_failure_time")) == first_at.replace(
        microsecond=0
    )
    # Attempts 1 and 2 were retried, not failures; attempt 3 is the failure.
    assert data.reports.last_retry["attempt"] == 2
    assert "retrying" not in data.reports.last_failure
    assert data.reports.last_failure is data.reports.last

    freezer.tick(timedelta(minutes=5))
    with pytest.raises(HomeAssistantError):
        await call(hass, "write", device_id_of(hass))
    assert data.reports.failures == 2
    assert sensor(hass, "failure_count") == "2"
    assert data.reports.last_failure_at == first_at + timedelta(minutes=5)
    assert dt_util.parse_datetime(
        sensor(hass, "last_failure_time")
    ) == data.reports.last_failure_at.replace(microsecond=0)


async def test_a_final_error_is_one_attempt_and_one_failure(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """An error that says it is final (`retryable = False`) ends the write on
    attempt 1 even with retries left: blesession files it as the failure
    (`retrying` is not set), so it counts once and leaves no `last_retry`."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    data = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    tag_writer.write_result = fail("Unsupported preset", exc=WriteRefused)

    with pytest.raises(HomeAssistantError, match="after 1 attempts: Unsupported preset"):
        await call(hass, "write", device_id_of(hass))

    assert tag_writer.write_prepared.await_count == 1
    assert sensor(hass, "failure_count") == "1"
    assert data.reports.last_retry is None
    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert (failed["attempt"], failed["error"]) == (1, "Unsupported preset")
    assert "retrying" not in failed


async def test_only_the_final_failed_attempt_logs_a_warning(
    hass: HomeAssistant, enable_bluetooth, tag_writer, caplog
) -> None:
    """A failed attempt a retry follows logs at DEBUG; the last one warns."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    tag_writer.write_result = fail("boom", connect=0.5)
    caplog.set_level(logging.DEBUG, logger="custom_components.ble_esl.services")

    with pytest.raises(HomeAssistantError, match="after 3 attempts: boom"):
        await call(hass, "write", device_id_of(hass))

    failed = [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.getMessage().startswith("Write failed to")
    ]
    assert [level for level, _ in failed] == [logging.DEBUG, logging.DEBUG, logging.WARNING]
    assert "(attempt 3/3): boom" in failed[-1][1]


async def test_a_report_that_cannot_be_built_does_not_stop_the_write(
    hass: HomeAssistant, enable_bluetooth, tag_writer, caplog
) -> None:
    """A bug building the breakdown files blesession's fallback report, which
    keeps whether the attempt is retried: the write goes on, and a failed
    write still counts once."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 2})
    data = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    from custom_components.ble_esl import services as svc

    def broken(hass, job, attempt):
        raise ValueError("bug")

    tag_writer.write_result = fail("boom", connect=0.5)
    with patch.object(svc, "_report", broken):
        with pytest.raises(HomeAssistantError, match="after 2 attempts: boom"):
            await call(hass, "write", device_id_of(hass))
        assert tag_writer.write_prepared.await_count == 2
        # The bug is not swallowed silently: one error with its traceback per attempt.
        logged = [
            r
            for r in caplog.records
            if r.levelno == logging.ERROR and "Could not build the write report" in r.message
        ]
        assert len(logged) == 2
        assert all(r.exc_info and r.exc_info[0] is ValueError for r in logged)
        assert data.reports.last_retry == {
            "operation": "write",
            "success": False,
            "error": "boom",
            "failed_stage": "connect",
            "attempt": 1,
            "retrying": True,
        }
        assert sensor(hass, "failure_count") == "1"
        failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
        assert (failed["attempt"], failed["error"]) == (2, "boom")
        assert "retrying" not in failed

        tag_writer.write_result = ok(transfer=0.1)
        assert (await respond(hass, "write", device_id_of(hass)))[device_id_of(hass)][
            "status"
        ] == "written"
    assert data.reports.last == {"operation": "write", "success": True, "attempt": 1}
    assert sensor(hass, "failure_count") == "1"


async def test_retry_pacing_follows_only_transfer_failures(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """Packets are paced more only after an attempt that failed mid-transfer.

    Attempt 1 fails to connect (no transfer stage): attempt 2 runs at full
    speed. Attempt 2 fails during the transfer: attempt 3 is paced. The
    pacing is reported on the attempt it applied to.
    """
    await setup_entry(hass, options={CONF_RETRY_COUNT: 4})
    outcomes = iter(
        [
            fail("connect", connect=0.4),
            fail("stalled", connect=0.1, handshake=0.2, transfer=1.5),
            fail("refresh timeout", connect=0.1, transfer=1.0, finish=30.0),
            ok(transfer=0.9),
        ]
    )
    pacing: list[float] = []

    async def hook(ble_device, preset, image, **kwargs):
        pacing.append(kwargs["pacing_s"])
        return next(outcomes)

    tag_writer.write_hook = hook
    await call(hass, "write", device_id_of(hass))

    # connect failure -> no pacing; transfer failure -> paced; the refresh
    # timeout (panel, not link) adds nothing on top.
    assert pacing == [0.0, 0.0, 0.05, 0.05]
    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert attrs["attempt"] == 4 and attrs["pacing_s"] == 0.05
    assert sensor(hass, "failure_count") == "0"

    # The action's response carries the same breakdown, pacing included.
    outcomes = iter([fail("stalled", transfer=1.0), ok(transfer=1.0)])
    response = await respond(hass, "write", device_id_of(hass))
    timing = response[device_id_of(hass)]["timing"]
    assert (timing["attempt"], timing["transfer_s"], timing["pacing_s"]) == (2, 1.0, 0.05)


async def test_encode_once_per_write_reused_across_retries(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    tag_writer.write_result = WriteResult(success=False, error="boom")
    with pytest.raises(HomeAssistantError):
        await call(hass, "write", device_id_of(hass))
    futures = {id(c.args[2]) for c in tag_writer.write_prepared.await_args_list}
    assert len(futures) == 1


# ── Targets ──────────────────────────────────────────────────────────────


async def test_target_by_entity_and_area(hass: HomeAssistant, wolink_entry, tag_writer) -> None:
    """Any target form the UI offers resolves to the tag."""
    from homeassistant.helpers import area_registry as ar, device_registry as dr

    await hass.services.async_call(
        DOMAIN,
        "write",
        {"entity_id": f"switch.zhsunyco_{IDENT}_write_lock", "payload": PAYLOAD},
        blocking=True,
    )
    assert tag_writer.write_prepared.await_count == 1

    area = ar.async_get(hass).async_get_or_create("Kitchen")
    dr.async_get(hass).async_update_device(device_id_of(hass), area_id=area.id)
    await hass.services.async_call(
        DOMAIN, "write", {"area_id": area.id, "payload": PAYLOAD}, blocking=True
    )
    assert tag_writer.write_prepared.await_count == 2


async def test_no_matching_target_is_an_error(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    with pytest.raises(HomeAssistantError, match="No loaded BLE ESL device matches"):
        await call(hass, "write", "not-a-device")
    assert tag_writer.write_prepared.await_count == 0


async def test_multi_device_call_continues_after_failure(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """One unreachable tag must not stop the remaining targets from being written."""
    await setup_entry(hass, address="66:66:54:20:00:01", options={CONF_RETRY_COUNT: 1})
    await setup_entry(hass, address="66:66:54:20:00:02", options={CONF_RETRY_COUNT: 1})

    async def fail_first(ble_device, preset, image, **kwargs):
        if tag_writer.write_prepared.await_count == 1:
            return WriteResult(success=False, error="boom")
        return WriteResult(success=True)

    tag_writer.write_hook = fail_first
    targets = [device_id_of(hass, "66:66:54:20:00:01"), device_id_of(hass, "66:66:54:20:00:02")]
    with pytest.raises(HomeAssistantError, match="boom"):
        await call(hass, "write", targets)

    assert tag_writer.write_prepared.await_count == 2  # both attempted
    failures = sorted(sensor(hass, "failure_count", ident) for ident in ("54200001", "54200002"))
    assert failures == ["0", "1"]


async def test_every_failing_target_counts_its_own_failure_once(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """Each tag keeps its own reports: when every target fails after its
    retries, every tag's Failure Count is 1, not one shared count."""
    await setup_entry(hass, address="66:66:54:20:00:01", options={CONF_RETRY_COUNT: 2})
    await setup_entry(hass, address="66:66:54:20:00:02", options={CONF_RETRY_COUNT: 2})
    tag_writer.write_result = fail("boom")

    targets = [device_id_of(hass, "66:66:54:20:00:01"), device_id_of(hass, "66:66:54:20:00:02")]
    with pytest.raises(HomeAssistantError, match="boom"):
        await call(hass, "write", targets)

    assert tag_writer.write_prepared.await_count == 4  # two attempts each
    for ident in ("54200001", "54200002"):
        assert sensor(hass, "failure_count", ident) == "1"
        assert sensor(hass, "last_failure_time", ident) != "unknown"
    for entry in hass.config_entries.async_entries(DOMAIN):
        assert entry.runtime_data.reports.failures == 1


async def test_multi_target_pipelines_encodes(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """The second tag has encoded before the first has finished transferring."""
    await setup_entry(hass, address="66:66:54:20:00:01")
    await setup_entry(hass, address="66:66:54:20:00:02")
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def slow_write(ble_device, preset, image, **kwargs):
        if not first_started.is_set():
            first_started.set()
            await release_first.wait()
        return WriteResult(success=True)

    tag_writer.write_hook = slow_write
    targets = [device_id_of(hass, "66:66:54:20:00:01"), device_id_of(hass, "66:66:54:20:00:02")]
    task = hass.async_create_task(call(hass, "write", targets))
    await first_started.wait()
    # While the first tag is still transferring, the second has already encoded.
    for _ in range(200):
        if len(tag_writer.encoded) == 2:
            break
        await asyncio.sleep(0.01)
    assert sorted(tag_writer.encoded) == ["66:66:54:20:00:01", "66:66:54:20:00:02"]
    assert tag_writer.write_prepared.await_count == 1
    release_first.set()
    await task
    assert tag_writer.write_prepared.await_count == 2


# ── write_guarded ────────────────────────────────────────────────────────


async def test_duplicate_guard_ignores_failed_write(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """Only a successful write may suppress a later identical write_guarded call."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 1, CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)

    tag_writer.write_result = WriteResult(success=False, error="boom")
    with pytest.raises(HomeAssistantError):
        await call(hass, "write_guarded", device_id)

    tag_writer.write_result = WriteResult(success=True)
    await call(hass, "write_guarded", device_id)  # same payload: must be sent
    assert tag_writer.write_prepared.await_count == 2

    await call(hass, "write_guarded", device_id)  # now a genuine duplicate
    assert tag_writer.write_prepared.await_count == 2


async def test_duplicate_request_cancels_pending_debounced_write(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    """Returning to the displayed image cancels a different pending payload."""
    entry = await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)

    await call(hass, "write_guarded", device_id, debounce_override_ms=0)
    await call(
        hass,
        "write_guarded",
        device_id,
        payload=[{"type": "text", "value": "different", "x": 0, "y": 0}],
        debounce_override_ms=5000,
    )
    assert entry.runtime_data.pending_write_cancel is not None

    await call(hass, "write_guarded", device_id)

    assert entry.runtime_data.pending_write_cancel is None
    await advance(hass, freezer, 6)
    assert tag_writer.write_prepared.await_count == 1


async def test_duplicate_dry_run_preserves_pending_debounced_write(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    """A preview of the displayed image does not cancel a real pending write."""
    entry = await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)

    await call(hass, "write_guarded", device_id, debounce_override_ms=0)
    await call(
        hass,
        "write_guarded",
        device_id,
        payload=[{"type": "text", "value": "different", "x": 0, "y": 0}],
        debounce_override_ms=5000,
    )
    generation = entry.runtime_data.write_generation
    pending_cancel = entry.runtime_data.pending_write_cancel

    response = await respond(hass, "write_guarded", device_id, dry_run=True)

    assert response[device_id] == {"status": "preview"}
    assert entry.runtime_data.write_generation == generation
    assert entry.runtime_data.pending_write_cancel is pending_cancel
    await advance(hass, freezer, 6)
    assert tag_writer.write_prepared.await_count == 2


async def test_duplicate_request_drops_fired_debounced_write_waiting_for_lock(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    """A duplicate request supersedes a timer that already fired on the lock."""
    entry = await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)
    lock = hass.data[DATA_LOCK]
    await call(hass, "write_guarded", device_id, debounce_override_ms=0)
    await lock.acquire()
    await call(
        hass,
        "write_guarded",
        device_id,
        payload=[{"type": "text", "value": "different", "x": 0, "y": 0}],
        debounce_override_ms=1000,
    )
    await advance(hass, freezer, 2, settle=False)
    assert entry.runtime_data.pending_write_cancel is None
    assert tag_writer.write_prepared.await_count == 1

    generation = entry.runtime_data.write_generation
    response = await respond(hass, "write_guarded", device_id)
    assert response[device_id] == {"status": "duplicate"}
    assert entry.runtime_data.write_generation > generation

    lock.release()
    await debounced_writes_done()
    assert tag_writer.write_prepared.await_count == 1


async def test_duplicate_guard_rechecked_under_lock(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """Same payload arriving while an identical write is in flight is skipped."""
    await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def slow_write(*args, **kwargs):
        first_started.set()
        await release_first.wait()
        return WriteResult(success=True)

    tag_writer.write_hook = slow_write
    first = hass.async_create_task(call(hass, "write_guarded", device_id))
    await first_started.wait()
    second = hass.async_create_task(call(hass, "write_guarded", device_id))
    await asyncio.sleep(0)
    release_first.set()
    await first
    await second
    assert tag_writer.write_prepared.await_count == 1


async def test_dry_run_guarded_is_preview_only(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)
    await call(hass, "write_guarded", device_id, dry_run=True)
    assert tag_writer.write_prepared.await_count == 0
    await call(hass, "write_guarded", device_id)  # not a duplicate of the dry run
    assert tag_writer.write_prepared.await_count == 1


# ── Debounce ─────────────────────────────────────────────────────────────


async def test_debounce_is_trailing_edge_with_last_payload(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    device_id = device_id_of(hass)
    await hass.services.async_call(
        DOMAIN,
        "write_guarded",
        {"device_id": device_id, "payload": text_payload("first"), "debounce_override_ms": 5000},
        blocking=True,
    )
    await advance(hass, freezer, 3)
    await hass.services.async_call(
        DOMAIN,
        "write_guarded",
        {"device_id": device_id, "payload": text_payload("second!"), "debounce_override_ms": 5000},
        blocking=True,
    )
    await advance(hass, freezer, 3)  # 6 s after the first call: timer was restarted
    assert tag_writer.write_prepared.await_count == 0

    await advance(hass, freezer, 3)  # 6 s after the second call
    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.sent_image().getpixel((0, 0))[0] == len(str(text_payload("second!")))
    assert wolink_entry.runtime_data.pending_write_cancel is None


async def test_guarded_requests_keep_arrival_order_when_renders_finish_out_of_order(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    """An older slow render cannot replace a newer guarded request."""
    from custom_components.ble_esl import services as svc

    entry = await setup_entry(hass)
    device_id = device_id_of(hass)
    original_executor = hass.async_add_executor_job
    older_render_started = asyncio.Event()
    resume_older_render = asyncio.Event()

    def delayed_executor(func, *args):
        if getattr(func, "func", None) is svc.render_image and func.args[2] == text_payload(
            "older"
        ):

            async def run_older_render():
                older_render_started.set()
                await resume_older_render.wait()
                return await original_executor(func, *args)

            return hass.async_create_task(run_older_render())
        return original_executor(func, *args)

    with patch.object(hass, "async_add_executor_job", delayed_executor):
        older = hass.async_create_task(
            respond(
                hass,
                "write_guarded",
                device_id,
                payload=text_payload("older"),
                debounce_override_ms=5000,
            )
        )
        await older_render_started.wait()

        newer_response = await respond(
            hass,
            "write_guarded",
            device_id,
            payload=text_payload("newer payload"),
            debounce_override_ms=5000,
        )
        assert newer_response[device_id]["status"] == "scheduled"
        pending_cancel = entry.runtime_data.pending_write_cancel
        newer_preview = entry.runtime_data.preview_coordinator.data

        resume_older_render.set()
        older_response = await older

    assert older_response[device_id] == {"status": "dropped"}
    assert entry.runtime_data.pending_write_cancel is pending_cancel
    assert entry.runtime_data.preview_coordinator.data == newer_preview
    await advance(hass, freezer, 6)
    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.sent_image().getpixel((0, 0))[0] == len(str(text_payload("newer payload")))


async def test_newer_plain_write_invalidates_older_guarded_render(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """A newer immediate write prevents an older guarded render from scheduling."""
    from custom_components.ble_esl import services as svc

    entry = await setup_entry(hass)
    device_id = device_id_of(hass)
    original_executor = hass.async_add_executor_job
    older_render_started = asyncio.Event()
    resume_older_render = asyncio.Event()

    def delayed_executor(func, *args):
        if getattr(func, "func", None) is svc.render_image and func.args[2] == text_payload(
            "older guarded"
        ):

            async def run_older_render():
                older_render_started.set()
                await resume_older_render.wait()
                return await original_executor(func, *args)

            return hass.async_create_task(run_older_render())
        return original_executor(func, *args)

    with patch.object(hass, "async_add_executor_job", delayed_executor):
        older = hass.async_create_task(
            respond(
                hass,
                "write_guarded",
                device_id,
                payload=text_payload("older guarded"),
                debounce_override_ms=5000,
            )
        )
        await older_render_started.wait()

        newer_response = await respond(hass, "write", device_id, payload=text_payload("newer"))
        assert newer_response[device_id]["status"] == "written"
        newer_preview = entry.runtime_data.preview_coordinator.data

        resume_older_render.set()
        older_response = await older

    assert older_response[device_id] == {"status": "dropped"}
    assert entry.runtime_data.pending_write_cancel is None
    assert entry.runtime_data.preview_coordinator.data == newer_preview
    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.sent_image().getpixel((0, 0))[0] == len(str(text_payload("newer")))


async def test_immediate_write_cancels_pending_debounced_write(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    device_id = device_id_of(hass)
    await call(hass, "write_guarded", device_id, debounce_override_ms=5000)
    assert wolink_entry.runtime_data.pending_write_cancel is not None

    await call(hass, "write", device_id)
    assert wolink_entry.runtime_data.pending_write_cancel is None
    await advance(hass, freezer, 10)
    assert tag_writer.write_prepared.await_count == 1


async def test_fired_debounced_write_dropped_when_superseded(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    """A debounced write whose timer fired but which is still queued on the
    BLE lock is dropped once an immediate write cancels it."""
    device_id = device_id_of(hass)
    lock = hass.data[DATA_LOCK]
    await lock.acquire()

    await hass.services.async_call(
        DOMAIN,
        "write_guarded",
        {"device_id": device_id, "payload": text_payload("stale"), "debounce_override_ms": 1000},
        blocking=True,
    )
    await advance(hass, freezer, 2, settle=False)  # timer fired; the write is queued on the lock
    assert wolink_entry.runtime_data.pending_write_cancel is None
    assert tag_writer.write_prepared.await_count == 0

    generation = wolink_entry.runtime_data.write_generation
    immediate = hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "write",
            {"device_id": device_id, "payload": text_payload("fresh!!")},
            blocking=True,
        )
    )
    while wolink_entry.runtime_data.write_generation == generation:
        await asyncio.sleep(0)
    lock.release()
    await immediate
    await debounced_writes_done()

    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.sent_image().getpixel((0, 0))[0] == len(str(text_payload("fresh!!")))


async def test_unload_cancels_pending_debounced_write(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    await call(hass, "write_guarded", device_id_of(hass), debounce_override_ms=5000)
    assert wolink_entry.runtime_data.pending_write_cancel is not None
    assert await hass.config_entries.async_unload(wolink_entry.entry_id)
    await advance(hass, freezer, 10)
    assert tag_writer.write_prepared.await_count == 0


async def test_unload_drops_debounced_write_queued_on_lock(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    lock = hass.data[DATA_LOCK]
    await lock.acquire()
    await call(hass, "write_guarded", device_id_of(hass), debounce_override_ms=1000)
    await advance(hass, freezer, 2, settle=False)  # fired, queued on the lock
    assert await hass.config_entries.async_unload(wolink_entry.entry_id)
    lock.release()
    await debounced_writes_done()
    assert tag_writer.write_prepared.await_count == 0


async def test_unload_drops_immediate_write_queued_on_lock(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """An immediate call waiting on the BLE lock is dropped on entry unload."""
    device_id = device_id_of(hass)
    data = wolink_entry.runtime_data
    lock = hass.data[DATA_LOCK]
    await lock.acquire()

    write_task = hass.async_create_task(respond(hass, "write", device_id))
    for _ in range(500):
        if data.write_serial.locked():
            break
        await asyncio.sleep(0.01)
    assert data.write_serial.locked()

    assert await hass.config_entries.async_unload(wolink_entry.entry_id)
    lock.release()

    response = await write_task
    assert response[device_id] == {"status": "dropped"}
    assert tag_writer.write_prepared.await_count == 0


async def test_unload_during_render_drops_guarded_write_without_updating_preview(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """A render that finishes after unload cannot send or persist a preview."""
    from custom_components.ble_esl import services as svc

    device_id = device_id_of(hass)
    data = wolink_entry.runtime_data
    original_render = svc.render_image
    render_started = Event()
    resume_render = Event()

    def blocking_render(*args, **kwargs):
        render_started.set()
        if not resume_render.wait(timeout=5):
            raise TimeoutError("test did not resume blocked render")
        return original_render(*args, **kwargs)

    with patch.object(svc, "render_image", blocking_render):
        write_task = hass.async_create_task(
            respond(
                hass,
                "write_guarded",
                device_id,
                debounce_override_ms=5000,
            )
        )
        for _ in range(500):
            if render_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert render_started.is_set()

        assert await hass.config_entries.async_unload(wolink_entry.entry_id)
        resume_render.set()
        response = await write_task

    assert response[device_id] == {"status": "dropped"}
    assert data.preview_coordinator.data is None
    assert data.pending_write_cancel is None
    assert tag_writer.write_prepared.await_count == 0


async def test_reload_during_transfer_forgets_uncertain_last_image(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """A late transfer completion cannot restore a stale duplicate baseline."""
    entry = await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)
    old_data = entry.runtime_data
    previous_payload = PAYLOAD
    next_payload = text_payload("new image")
    await call(hass, "write", device_id, payload=previous_payload)

    transfer_started = asyncio.Event()
    finish_transfer = asyncio.Event()

    async def delayed_write(ble_device, preset, image, **kwargs):
        transfer_started.set()
        await finish_transfer.wait()
        return WriteResult(success=True)

    tag_writer.write_hook = delayed_write
    write_task = hass.async_create_task(call(hass, "write", device_id, payload=next_payload))
    await transfer_started.wait()

    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.last_image_data is None

    finish_transfer.set()
    await write_task
    assert old_data.last_image_data is None
    assert old_data.image_store.images.written is None

    response = await respond(hass, "write_guarded", device_id, payload=previous_payload)
    assert response[device_id]["status"] == "written"
    assert tag_writer.write_prepared.await_count == 3


async def test_cancelling_a_write_while_its_timer_stops_is_not_swallowed(
    hass: HomeAssistant, wolink_entry, tag_writer, monkeypatch
) -> None:
    """Cancelling the write while the duration timer winds down propagates,
    and the write still clears its in-progress state."""
    from custom_components.ble_esl import services as svc

    stopping = asyncio.Event()
    release = asyncio.Event()

    async def slow_to_stop(data):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopping.set()
            await release.wait()
            raise

    monkeypatch.setattr(svc, "_update_duration_loop", slow_to_stop)
    job = await svc.build_write_job_from_data(hass, wolink_entry, {"payload": PAYLOAD})
    write_task = hass.async_create_task(svc.run_ble_write(hass, job))
    await stopping.wait()
    write_task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await write_task
    assert wolink_entry.runtime_data.start_time is None
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_connectivity").state == "off"


# ── Unexpected errors ────────────────────────────────────────────────────


async def test_unexpected_error_keeps_other_targets_failures_as_note(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    await setup_entry(hass, address="66:66:54:20:00:01", options={CONF_RETRY_COUNT: 1})
    await setup_entry(hass, address="66:66:54:20:00:02", options={CONF_RETRY_COUNT: 1})

    """A bug in the pipeline itself (not a failed attempt: anything the
    attempt raises is one) keeps its traceback and the other tags' failures."""
    from custom_components.ble_esl import services as svc

    real_guard = svc._guard

    def guard(job):
        # The guard is the pipeline's own code under the BLE lock; blesession
        # propagates what it raises. (A report that fails to build is no
        # longer such a bug: it is filed as a fallback report.)
        if job.address == "66:66:54:20:00:01":
            raise ValueError("bug")
        return real_guard(job)

    tag_writer.write_result = fail("boom")
    targets = [device_id_of(hass, "66:66:54:20:00:01"), device_id_of(hass, "66:66:54:20:00:02")]
    with patch.object(svc, "_guard", guard), pytest.raises(ValueError, match="bug") as excinfo:
        await call(hass, "write", targets)
    assert any("boom" in note for note in getattr(excinfo.value, "__notes__", []))


async def test_skipped_write_discards_failed_encode_quietly(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    """A write skipped under the lock consumes its encode future, so a failing
    encode never logs 'exception was never retrieved'."""
    from custom_components.ble_esl.esl_ble.wolink import WolinkProtocol

    encodes: list[int] = []

    def broken(preset, image, address):
        encodes.append(1)
        raise RuntimeError("encode failed")

    unhandled: list = []
    hass.loop.set_exception_handler(lambda loop, ctx: unhandled.append(ctx))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(WolinkProtocol, "prepare_image", staticmethod(broken))
        # Debounced, so the lock is first checked under the BLE lock. Hold
        # that lock until the encode has failed, so the guard declines a
        # finished (not a cancelled) encode future.
        await call(hass, "write_guarded", device_id_of(hass), debounce_override_ms=1000)
        wolink_entry.runtime_data.write_lock = True
        ble_lock = hass.data[DATA_LOCK]
        await ble_lock.acquire()
        try:
            # Fire the timer without async_block_till_done: on older HA it
            # would wait for the write queued on the lock held here.
            freezer.tick(timedelta(seconds=2))
            async_fire_time_changed(hass, dt_util.utcnow())
            # Wait in real time: on older HA the frozen clock also stops the
            # event loop's, so asyncio.sleep(0.01) would never return.
            for _ in range(500):
                if encodes:
                    break
                await hass.async_add_executor_job(time.sleep, 0.01)
            # Let the raising encode settle its future before the guard runs.
            await hass.async_add_executor_job(time.sleep, 0.05)
        finally:
            ble_lock.release()
        await debounced_writes_done()
        await hass.async_block_till_done()
    import gc

    gc.collect()
    assert encodes  # the failing encode really ran
    assert wolink_entry.runtime_data.reports.last["skipped"] == "locked"
    assert tag_writer.write_prepared.await_count == 0
    assert unhandled == []


# ── Response data ────────────────────────────────────────────────────────


async def respond(hass: HomeAssistant, service: str, target, **data):
    return await hass.services.async_call(
        DOMAIN,
        service,
        {"device_id": target, "payload": PAYLOAD, **data},
        blocking=True,
        return_response=True,
    )


async def test_response_written(hass: HomeAssistant, wolink_entry, tag_writer) -> None:
    device_id = device_id_of(hass)
    response = await respond(hass, "write", device_id)
    assert set(response) == {device_id}
    outcome = response[device_id]
    assert outcome["status"] == "written"
    assert outcome["attempts"] == 1
    assert outcome["duration_s"] >= 0
    assert outcome["timing"]["success"] is True and outcome["timing"]["transfer_s"] == 0.1


async def test_response_reports_failure_instead_of_raising(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """With a response requested, a failed tag is reported, not raised."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 2})
    tag_writer.write_result = fail("boom", connect=0.5)

    response = await respond(hass, "write", device_id_of(hass))

    outcome = response[device_id_of(hass)]
    assert outcome["status"] == "failed"
    assert outcome["error"] == "boom"
    assert outcome["attempts"] == 2
    timing = outcome["timing"]
    assert list(timing)[:7] == [
        "operation",
        "success",
        "error",
        "failed_stage",
        "likely_cause",
        "likely_cause_key",
        "attempt",
    ]
    assert timing["failed_stage"] == "connect"
    assert timing["likely_cause"] == "The BLE link could not be established."
    # The stable name of that generic sentence, for a translated rendering.
    assert timing["likely_cause_key"] == "connect.failed"
    assert timing["connect_s"] == 0.5
    assert sensor(hass, "failure_count") == "1"  # sensors still updated


async def test_response_mixed_targets(hass: HomeAssistant, enable_bluetooth, tag_writer) -> None:
    await setup_entry(hass, address="66:66:54:20:00:01", options={CONF_RETRY_COUNT: 1})
    await setup_entry(hass, address="66:66:54:20:00:02", options={CONF_RETRY_COUNT: 1})
    first, second = device_id_of(hass, "66:66:54:20:00:01"), device_id_of(hass, "66:66:54:20:00:02")

    async def fail_first(ble_device, preset, image, **kwargs):
        return WriteResult(success=ble_device.address != "66:66:54:20:00:01", error="boom")

    tag_writer.write_hook = fail_first
    response = await respond(hass, "write", [first, second])
    assert response[first]["status"] == "failed"
    assert response[second]["status"] == "written"


async def test_response_guarded_statuses(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    entry = await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)

    assert (await respond(hass, "write_guarded", device_id, dry_run=True))[device_id] == {
        "status": "preview"
    }

    assert (await respond(hass, "write_guarded", device_id))[device_id]["status"] == "written"
    assert (await respond(hass, "write_guarded", device_id))[device_id] == {"status": "duplicate"}

    entry.runtime_data.write_lock = True
    assert (await respond(hass, "write_guarded", device_id, payload=text_payload("new")))[
        device_id
    ] == {"status": "locked"}
    entry.runtime_data.write_lock = False

    response = await respond(
        hass, "write_guarded", device_id, payload=text_payload("newer"), debounce_override_ms=5000
    )
    assert response[device_id] == {"status": "scheduled", "delay_ms": 5000}
    await advance(hass, freezer, 6)
    assert tag_writer.write_prepared.await_count == 2


async def test_response_locked_for_write_guarded(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    wolink_entry.runtime_data.write_lock = True
    response = await respond(hass, "write_guarded", device_id_of(hass))
    assert response[device_id_of(hass)] == {"status": "locked"}
    assert tag_writer.write_prepared.await_count == 0


async def test_plain_write_ignores_write_lock(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """ble_esl.write ignores the Write Lock: only write_guarded honours it."""
    wolink_entry.runtime_data.write_lock = True
    response = await respond(hass, "write", device_id_of(hass))
    assert response[device_id_of(hass)]["status"] == "written"
    assert tag_writer.write_prepared.await_count == 1


async def test_lock_turned_on_during_debounce_stops_guarded_write(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    """The lock is checked again when a debounced write fires."""
    device_id = device_id_of(hass)
    response = await respond(hass, "write_guarded", device_id, debounce_override_ms=5000)
    assert response[device_id]["status"] == "scheduled"
    wolink_entry.runtime_data.write_lock = True
    await advance(hass, freezer, 6)
    assert tag_writer.write_prepared.await_count == 0
    assert wolink_entry.runtime_data.reports.last["skipped"] == "locked"


async def test_plain_write_retries_after_lock_turned_on(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """A lock switched on between attempts does not stop a plain write's retry."""
    data = wolink_entry.runtime_data

    async def hook(ble_device, preset, image, **kwargs):
        data.write_lock = True  # flipped during attempt 1
        if tag_writer.write_prepared.await_count == 1:
            return fail("first try", connect=0.1)
        return ok(transfer=0.1)

    tag_writer.write_hook = hook
    response = await respond(hass, "write", device_id_of(hass))

    assert response[device_id_of(hass)]["status"] == "written"
    assert tag_writer.write_prepared.await_count == 2


async def test_lock_does_not_stop_dropped_plain_write(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """Invalidation still applies to ble_esl.write while the lock is on."""
    device_id = device_id_of(hass)
    data = wolink_entry.runtime_data
    data.write_lock = True
    lock = hass.data[DATA_LOCK]
    await lock.acquire()

    write_task = hass.async_create_task(respond(hass, "write", device_id))
    for _ in range(500):
        if data.write_serial.locked():
            break
        await asyncio.sleep(0.01)
    assert data.write_serial.locked()

    assert await hass.config_entries.async_unload(wolink_entry.entry_id)
    lock.release()

    assert (await write_task)[device_id] == {"status": "dropped"}
    assert tag_writer.write_prepared.await_count == 0


async def test_no_target_still_raises_with_response(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    with pytest.raises(HomeAssistantError, match="No loaded BLE ESL device matches"):
        await respond(hass, "write", "not-a-device")


# ── Persistence across restarts ──────────────────────────────────────────


async def test_last_images_survive_a_reload(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer, hass_storage
) -> None:
    """The last written and last rendered image are kept in .storage, so after
    a restart Prevent Duplicate Send still knows the tag's image, the image
    entities are not blank, and Display In Sync is right."""
    device_id = device_id_of(hass)
    await call(hass, "write", device_id)
    # No wait for the delayed save: unloading flushes it, so a reload right
    # after a write restores the new image, not the previous one.

    key = f"{DOMAIN}.{wolink_entry.entry_id}.images"
    await hass.config_entries.async_reload(wolink_entry.entry_id)
    await hass.async_block_till_done()
    stored = hass_storage[key]["data"]
    assert stored["written"]["png"] == stored["preview"]["png"]
    written_at = stored["written"]["at"]

    data = wolink_entry.runtime_data
    assert data.last_image_data is not None
    image = hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content")
    assert image.state == written_at  # restored with its original timestamp
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_display_in_sync").state == "on"

    # The same payload after the restart is a duplicate: nothing is sent.
    hass.config_entries.async_update_entry(
        wolink_entry, options={CONF_PREVENT_DUPLICATE_SEND: True}
    )
    await hass.async_block_till_done()
    response = await respond(hass, "write_guarded", device_id_of(hass))
    assert response[device_id_of(hass)]["status"] == "duplicate"
    assert tag_writer.write_prepared.await_count == 1  # only the write before the reload


async def test_newer_preview_survives_a_reload_as_out_of_sync(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer, hass_storage
) -> None:
    """A dry_run rendered after the last write is remembered as such."""
    await call(hass, "write", device_id_of(hass))
    await call(hass, "write", device_id_of(hass), dry_run=True, payload=[*PAYLOAD, *PAYLOAD])
    await advance(hass, freezer, 2)

    await hass.config_entries.async_reload(wolink_entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_display_in_sync").state == "off"
    assert hass.states.get(f"image.zhsunyco_{IDENT}_preview_content").state != "unknown"


async def test_stored_images_are_removed_with_the_entry(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer, hass_storage
) -> None:
    await call(hass, "write", device_id_of(hass))
    await advance(hass, freezer, 2)
    key = f"{DOMAIN}.{wolink_entry.entry_id}.images"
    assert key in hass_storage

    await hass.config_entries.async_remove(wolink_entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


# ── Lock scope: one attempt at a time, one write per tag ─────────────────


async def test_other_tags_write_between_a_failing_tags_attempts(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """The BLE lock covers one attempt, not a whole retry sequence: while a
    failing tag pauses before its retry, the tags queued behind it write."""
    a, b = "66:66:54:20:00:01", "66:66:54:20:00:02"
    await setup_entry(hass, address=a, options={CONF_RETRY_COUNT: 2})
    await setup_entry(hass, address=b, options={CONF_RETRY_COUNT: 2})

    class QueuedLock(asyncio.Lock):
        """Tells when a second writer waits on the BLE lock."""

        def __init__(self) -> None:
            super().__init__()
            self.queued = asyncio.Event()

        async def acquire(self) -> bool:
            if self.locked():
                self.queued.set()
            return await super().acquire()

    lock = hass.data[DATA_LOCK] = QueuedLock()
    first_try = asyncio.Event()
    order: list[str] = []

    async def hook(ble_device, preset, image, **kwargs):
        order.append(ble_device.address[-2:])
        if ble_device.address == a and order.count("01") == 1:
            first_try.set()
            await lock.queued.wait()  # b is waiting behind this attempt
            return fail("first try", connect=0.1)
        return ok(transfer=0.1)

    tag_writer.write_hook = hook
    # a's first attempt holds the lock before b is queued behind it.
    write_a = hass.async_create_task(respond(hass, "write", device_id_of(hass, a)))
    await first_try.wait()
    write_b = hass.async_create_task(respond(hass, "write", device_id_of(hass, b)))
    response_a, response_b = await asyncio.gather(write_a, write_b)

    assert response_a[device_id_of(hass, a)]["status"] == "written"
    assert response_b[device_id_of(hass, b)]["status"] == "written"
    assert order == ["01", "02", "01"]  # b went first while a waited to retry


async def test_two_writes_to_one_tag_do_not_interleave(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """The per-tag lock keeps a second write to the same tag behind the first
    one's retries, so the tag's write state is never shared by two writes."""
    order: list[str] = []
    calls = 0

    async def hook(ble_device, preset, image, **kwargs):
        nonlocal calls
        calls += 1
        order.append(f"w{image.getpixel((0, 0))[0]}")
        if calls == 1:
            return fail("first try", connect=0.1)
        return ok(transfer=0.1)

    tag_writer.write_hook = hook
    device_id = device_id_of(hass)
    first = hass.async_create_task(call(hass, "write", device_id))
    await asyncio.sleep(0)  # let the first write take the tag's lock
    second = hass.async_create_task(call(hass, "write", device_id, payload=[*PAYLOAD, *PAYLOAD]))
    await asyncio.gather(first, second)

    # first write: two attempts back to back; then the second write.
    assert order[0] == order[1] and order[2] != order[0]


async def test_guards_are_rechecked_before_a_retry(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """Turning the Write Lock on while a write waits to retry stops it."""
    data = wolink_entry.runtime_data

    async def hook(ble_device, preset, image, **kwargs):
        data.write_lock = True  # flipped during attempt 1
        return fail("first try", connect=0.1)

    tag_writer.write_hook = hook
    response = await respond(hass, "write_guarded", device_id_of(hass))

    assert response[device_id_of(hass)]["status"] == "locked"
    assert tag_writer.write_prepared.await_count == 1  # no second attempt
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_connectivity").state == "off"


async def test_declined_attempt_is_reported_as_skipped(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    """A guard that declines under the lock says so on the breakdown, and is
    not counted or published as a failure."""
    data = wolink_entry.runtime_data

    async def hook(ble_device, preset, image, **kwargs):
        data.write_lock = True  # flipped during attempt 1
        return fail("first try", connect=0.1)

    tag_writer.write_hook = hook
    await respond(hass, "write_guarded", device_id_of(hass))

    report = data.reports.last
    assert report["success"] is False
    assert report["skipped"] == "locked"  # a scalar: it goes on the entity
    assert "error" not in report
    # Attempt 1 failed with a retry to follow, so it is a retry, not a failure.
    assert data.reports.last_retry["retrying"] is True
    assert data.reports.failures == 0
    # Declining is not failing: the write ends as "locked", so the failure
    # sensors stay where they were.
    assert sensor(hass, "failure_count") == "0"
    assert sensor(hass, "last_failure_time") == "unknown"


async def test_write_declined_before_any_attempt_reaches_the_entity(
    hass: HomeAssistant, wolink_entry, tag_writer, freezer
) -> None:
    """A write the guard stops on arrival still publishes its `skipped`.

    A debounced write checks the write lock only when it fires, so the guard
    declines attempt 1 and nothing ever runs — the duration sensor is
    not touched by the write itself, and the entity only rewrites its
    attributes when its coordinator fires. Without a nudge the skip would
    sit in `reports.last`, visible in the diagnostics download while the
    entity still showed the previous write.
    """
    data = wolink_entry.runtime_data
    await call(hass, "write", device_id_of(hass))  # a successful write first
    assert hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes["success"]

    written_duration = sensor(hass, "write_duration")
    wakes: list[float] = []
    remove = data.duration_coordinator.async_add_listener(
        lambda: wakes.append(data.duration_coordinator.data)
    )

    scheduled = await respond(hass, "write_guarded", device_id_of(hass), debounce_override_ms=1000)
    assert scheduled[device_id_of(hass)]["status"] == "scheduled"
    data.write_lock = True  # flipped during the debounce wait
    await advance(hass, freezer, 2)
    remove()
    # Woken exactly once, with the value it already had.
    assert wakes == [float(written_duration)]

    assert tag_writer.write_prepared.await_count == 1  # the first write only
    attrs = hass.states.get(f"sensor.zhsunyco_{IDENT}_write_duration").attributes
    assert (attrs["success"], attrs["skipped"]) == (False, "locked")
    assert "error" not in attrs
    # Only the attributes moved: the state is still the last real write's
    # duration, because nothing was written this time.
    assert sensor(hass, "write_duration") == written_duration
    assert hass.states.get(f"binary_sensor.zhsunyco_{IDENT}_connectivity").state == "off"
    assert sensor(hass, "failure_count") == "0"


async def test_a_dropped_link_mid_transfer_reads_as_a_lost_link(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    """blesession ends a wait the moment the link goes; the breakdown names
    the stage it died in and gives the generic `link_lost` reading."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 1})
    tag_writer.write_result = fail(
        "The link dropped while waiting for part 12",
        exc=SessionDropped,
        connect=0.2,
        handshake=0.1,
        transfer=0.4,
    )

    with pytest.raises(HomeAssistantError, match="The link dropped"):
        await call(hass, "write", device_id_of(hass))

    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert failed["failed_stage"] == "transfer"
    assert failed["likely_cause"].startswith("The link to the tag went away mid-session")
    assert failed["likely_cause_key"] == "link_lost"


async def test_timed_out_attempt_is_not_retried(
    hass: HomeAssistant, enable_bluetooth, tag_writer, monkeypatch
) -> None:
    """An attempt that hit the bound means a dead transport; the write fails
    without spending the remaining retries on the same path."""
    await setup_entry(hass, options={CONF_RETRY_COUNT: 3})
    from custom_components.ble_esl import services as svc

    monkeypatch.setattr(svc, "ATTEMPT_TIMEOUT_S", 0.05)

    async def hang(ble_device, preset, image, *, trace, **kwargs):
        with trace.timed("transfer"):
            await asyncio.Event().wait()

    tag_writer.write_hook = hang
    with pytest.raises(HomeAssistantError, match="after 1 attempts: Attempt timed out"):
        await call(hass, "write", device_id_of(hass))

    assert tag_writer.write_prepared.await_count == 1
    assert sensor(hass, "failure_count") == "1"
    failed = hass.states.get(f"sensor.zhsunyco_{IDENT}_last_failure_time").attributes
    assert failed["timed_out"] is True and failed["failed_stage"] == "transfer"
    assert "cut at its bound" in failed["likely_cause"]


@pytest.mark.parametrize(
    ("error", "retried"),
    [
        (NotificationTimeout(1, step="x"), True),
        (WolinkError(2), True),
        # What the tag exposes does not change between attempts...
        (GattMismatch("ETAG service is missing"), False),
        (WriteRefused("Unsupported XTE preset"), False),
        # ...but a write size read before the MTU is negotiated can.
        (GattMismatch("ETAG write size 20 is too small", retryable=True), True),
    ],
)
def test_only_an_error_that_can_change_is_retried(error, retried) -> None:
    """The retry decision reads the error's own `retryable`; pacing is booked on top."""
    attempt = Attempt(number=1, trace=SessionTrace(), error=error)
    assert _retry(attempt) is retried
    assert "transfer_failures" not in attempt.state  # no stage failed here: no pacing


def test_a_retry_after_a_transfer_failure_books_pacing_a_final_error_does_not() -> None:
    trace = SessionTrace()
    with pytest.raises(NotificationTimeout), trace.timed(STAGE_TRANSFER):
        raise NotificationTimeout(1, step="part 3")
    retried = Attempt(number=1, trace=trace, error=NotificationTimeout(1, step="part 3"))
    assert _retry(retried) is True
    assert retried.state["transfer_failures"] == 1

    trace = SessionTrace()
    with pytest.raises(WriteRefused), trace.timed(STAGE_TRANSFER):
        raise WriteRefused("declined")
    final = Attempt(number=1, trace=trace, error=WriteRefused("declined"))
    assert _retry(final) is False
    assert "transfer_failures" not in final.state


def test_a_timed_out_attempt_is_not_retried() -> None:
    attempt = Attempt(number=1, trace=SessionTrace(), error=AttemptTimedOut(600), timed_out=True)
    assert _retry(attempt) is False


# ── ble_esl.flash_led ────────────────────────────────────────────────────


@pytest.fixture
def led_tag(tag_writer):
    """The WOLINK test tag, given an LED and a stubbed flash_led hook."""
    import dataclasses
    from unittest.mock import AsyncMock

    from custom_components.ble_esl.esl_ble.wolink import WolinkProtocol

    flash = AsyncMock()
    with (
        patch.object(
            WolinkProtocol,
            "capabilities",
            dataclasses.replace(WolinkProtocol.capabilities, led=True),
        ),
        patch.object(WolinkProtocol, "flash_led", flash),
    ):
        yield flash


async def flash(hass: HomeAssistant, target, **data) -> None:
    """`target` is a device id or a list of them."""
    await hass.services.async_call(
        DOMAIN, "flash_led", {"device_id": target, **data}, blocking=True
    )


async def test_flash_led_defaults_to_white_every_500ms_for_10s(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    await flash(hass, device_id_of(hass))

    led_tag.assert_awaited_once()
    assert led_tag.await_args.kwargs["rgb"] == (255, 255, 255)
    assert led_tag.await_args.kwargs["interval_ms"] == 500
    assert led_tag.await_args.kwargs["duration_s"] == 10


async def test_flash_led_rounds_each_channel_to_on_or_off(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    await flash(hass, device_id_of(hass), rgb_color=[200, 127, 0], interval_ms=250, duration_s=5)

    kwargs = led_tag.await_args.kwargs
    assert kwargs["rgb"] == (255, 0, 0)
    assert (kwargs["interval_ms"], kwargs["duration_s"]) == (250, 5)


@pytest.mark.parametrize(
    "data",
    [
        {"rgb_color": [127, 0, 0]},  # rounds to black
        {"rgb_color": [0, 0, 0]},
        {"rgb_color": [256, 0, 0]},
        {"rgb_color": [255, 0]},
        {"interval_ms": 99},
        {"interval_ms": 65536},
        {"duration_s": 0},
        {"duration_s": 3601},
    ],
)
async def test_flash_led_rejects_invalid_fields(
    hass: HomeAssistant, wolink_entry, led_tag, data
) -> None:
    with pytest.raises(vol.Invalid):
        await flash(hass, device_id_of(hass), **data)
    led_tag.assert_not_awaited()


async def test_flash_led_refuses_a_protocol_without_an_led(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    with pytest.raises(HomeAssistantError, match=r"Zhsunyco .*no LED support"):
        await flash(hass, device_id_of(hass))
    tag_writer.write_prepared.assert_not_awaited()


async def test_flash_led_refuses_a_model_without_an_led(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    """The protocol has an LED, this model does not (has_led of its preset)."""
    from custom_components.ble_esl.esl_ble.wolink import WolinkProtocol

    seen = []

    def has_led(self, preset):
        seen.append(preset.key)
        return False

    with (
        patch.object(WolinkProtocol, "has_led", has_led),
        pytest.raises(HomeAssistantError, match=r"Zhsunyco .*no LED support"),
    ):
        await flash(hass, device_id_of(hass))
    assert seen
    led_tag.assert_not_awaited()


async def test_flash_led_reports_a_tag_in_no_radios_range(
    hass: HomeAssistant, wolink_entry, tag_writer, led_tag
) -> None:
    """An unreachable tag fails inside its own attempts, like a write does."""
    tag_writer.available = False
    with pytest.raises(HomeAssistantError, match=r"Zhsunyco .*No connectable radio"):
        await flash(hass, device_id_of(hass))
    led_tag.assert_not_awaited()


OTHER = "66:66:54:20:00:56"


async def second_tag(hass: HomeAssistant, *, led: bool = True):
    """A second WOLINK entry; `led=False` gives it a protocol without an LED."""
    entry = await setup_entry(hass, address=OTHER)
    if not led:
        entry.runtime_data.protocol = esl_ble.get("etag")
    return entry


async def test_flash_led_skips_targets_without_an_led(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    await second_tag(hass, led=False)

    await flash(hass, [device_id_of(hass), device_id_of(hass, OTHER)])

    led_tag.assert_awaited_once()
    assert led_tag.await_args.args[0].address == "66:66:54:20:00:55"


async def test_flash_led_with_only_unsupported_targets_is_an_error(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    entry = await second_tag(hass, led=False)
    wolink_entry.runtime_data.protocol = esl_ble.get("etag")

    with pytest.raises(HomeAssistantError, match="no LED support") as info:
        await flash(hass, [device_id_of(hass), device_id_of(hass, OTHER)])

    assert wolink_entry.title in str(info.value) and entry.title in str(info.value)
    led_tag.assert_not_awaited()


async def test_flash_led_one_unreachable_tag_does_not_stop_the_other(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    entry = await second_tag(hass)

    def fake_ble_device(hass, address, **kwargs):
        if address == OTHER:
            raise Unreachable(address)
        return BLEDevice(address, "WOLINK", {})

    with (
        patch.object(svc, "ble_device_or_raise", fake_ble_device),
        pytest.raises(HomeAssistantError, match="No connectable radio") as info,
    ):
        await flash(hass, [device_id_of(hass), device_id_of(hass, OTHER)])

    assert entry.title in str(info.value) and wolink_entry.title not in str(info.value)
    led_tag.assert_awaited_once()
    assert led_tag.await_args.args[0].address == "66:66:54:20:00:55"


async def test_flash_led_programming_errors_carry_the_other_failures(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    await second_tag(hass)
    led_tag.side_effect = DeviceError("link lost")
    real = svc.run_attempts

    async def run_attempts(attempt_fn, **kwargs):
        if OTHER in kwargs["name"]:
            raise KeyError("bug")  # a programming error, not an attempt failure
        return await real(attempt_fn, **kwargs)

    with (
        patch.object(svc, "run_attempts", run_attempts),
        pytest.raises(KeyError) as info,
    ):
        await flash(hass, [device_id_of(hass), device_id_of(hass, OTHER)])

    assert any("Other targets failed" in note for note in info.value.__notes__)


async def test_flash_led_leaves_a_tag_unloaded_while_it_waited(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    data = wolink_entry.runtime_data
    async with data.write_serial:
        task = hass.async_create_task(flash(hass, device_id_of(hass)))
        await asyncio.sleep(0.05)
        data.lifecycle_generation += 1  # what unloading the entry does
    await task  # quietly

    led_tag.assert_not_awaited()


async def test_flash_led_retries_once_then_reports_the_failure(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    led_tag.side_effect = [DeviceError("link lost"), None]
    await flash(hass, device_id_of(hass))
    assert led_tag.await_count == 2

    led_tag.reset_mock()
    led_tag.side_effect = DeviceError("link lost")
    with pytest.raises(HomeAssistantError, match=r"after 2 attempts: link lost"):
        await flash(hass, device_id_of(hass))
    assert led_tag.await_count == 2


async def test_flash_led_is_not_a_write(
    hass: HomeAssistant, wolink_entry, led_tag, tag_writer
) -> None:
    """No write report, no failure count, no write guard, no image."""
    data = wolink_entry.runtime_data
    led_tag.side_effect = DeviceError("link lost")
    with pytest.raises(HomeAssistantError):
        await flash(hass, device_id_of(hass))
    led_tag.side_effect = None
    await flash(hass, device_id_of(hass))

    assert data.reports.last is None and data.reports.sessions == 0
    assert sensor(hass, "failure_count") == "0"
    assert hass.states.get(f"image.zhsunyco_{IDENT}_last_updated_content").state == "unknown"
    tag_writer.write_prepared.assert_not_awaited()


async def test_flash_led_waits_for_a_running_write(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    """It takes the tag's write_serial and the BLE lock like an image write."""
    data = wolink_entry.runtime_data
    async with data.write_serial:
        task = hass.async_create_task(flash(hass, device_id_of(hass)))
        await asyncio.sleep(0.05)
        led_tag.assert_not_awaited()
    await task
    led_tag.assert_awaited_once()

    async with hass.data[DATA_LOCK]:
        task = hass.async_create_task(flash(hass, device_id_of(hass)))
        await asyncio.sleep(0.05)
        assert led_tag.await_count == 1
    await task
    assert led_tag.await_count == 2


async def test_flash_led_works_while_the_write_lock_switch_is_on(
    hass: HomeAssistant, wolink_entry, led_tag
) -> None:
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": f"switch.zhsunyco_{IDENT}_write_lock"},
        blocking=True,
    )
    await flash(hass, device_id_of(hass))
    led_tag.assert_awaited_once()


# ── led option of write / write_guarded ──────────────────────────────────


@pytest.mark.parametrize("schema", [WRITE_SERVICE_SCHEMA, WRITE_GUARDED_SERVICE_SCHEMA])
def test_led_option_schema(schema) -> None:
    assert "led" not in schema({"payload": []})
    assert schema({"payload": [], "led": {}})["led"] == LedFlash((255, 255, 255), 500, 10)
    assert schema({"payload": [], "led": None})["led"] == LedFlash((255, 255, 255), 500, 10)
    assert schema({"payload": [], "led": {"rgb_color": [200, 127, 0], "interval_ms": 250}})[
        "led"
    ] == LedFlash((255, 0, 0), 250, 10)
    assert schema({"payload": [], "led": {"duration_s": 3600, "interval_ms": 65535}})[
        "led"
    ] == LedFlash((255, 255, 255), 65535, 3600)


@pytest.mark.parametrize(
    "led",
    [
        "white",
        [255, 0, 0],
        {"rgb_color": [127, 0, 0]},  # black once rounded
        {"rgb_color": [255, 0]},
        {"interval_ms": 99},
        {"interval_ms": 65536},
        {"duration_s": 0},
        {"duration_s": 3601},
        {"colour": [255, 0, 0]},  # unknown key
    ],
)
def test_led_option_schema_rejects(led) -> None:
    with pytest.raises(vol.Invalid):
        WRITE_SERVICE_SCHEMA({"payload": [], "led": led})


@pytest.mark.parametrize("service", ["write", "write_guarded"])
async def test_write_hands_the_led_to_the_protocol(
    hass: HomeAssistant, wolink_entry, tag_writer, service
) -> None:
    device_id = device_id_of(hass)
    await call(
        hass, service, device_id, debounce_override_ms=0
    ) if service == "write_guarded" else await call(hass, service, device_id)
    assert "led" not in tag_writer.write_prepared.await_args.kwargs

    await call(
        hass,
        service,
        device_id,
        led={"rgb_color": [0, 255, 0], "duration_s": 5},
        payload=text_payload("again"),
    )
    assert tag_writer.write_prepared.await_args.kwargs["led"] == LedFlash((0, 255, 0), 500, 5)


async def test_empty_led_reaches_the_protocol_with_the_defaults(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    await call(hass, "write", device_id_of(hass), led={})
    assert tag_writer.write_prepared.await_args.kwargs["led"] == LedFlash((255, 255, 255), 500, 10)


async def test_write_response_reports_the_led_outcome(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    device_id = device_id_of(hass)
    for outcome, error in (("flashed", None), ("unsupported", None), ("failed", "no echo")):
        tag_writer.write_result = WriteResult(success=True, led=outcome, led_error=error)
        response = await respond(hass, "write", device_id, led={}, payload=text_payload(outcome))
        result = response[device_id]
        assert result["status"] == "written" and result["attempts"] == 1
        assert result["led"] == outcome
        assert result.get("led_error") == error

    tag_writer.write_result = WriteResult(success=True)
    response = await respond(hass, "write", device_id, payload=text_payload("plain"))
    assert "led" not in response[device_id] and "led_error" not in response[device_id]


async def test_debounced_write_flashes_with_the_last_calls_led(
    hass: HomeAssistant, enable_bluetooth, tag_writer, freezer
) -> None:
    await setup_entry(hass)
    device_id = device_id_of(hass)
    await call(
        hass,
        "write_guarded",
        device_id,
        led={"rgb_color": [255, 0, 0]},
        payload=text_payload("a"),
        debounce_override_ms=5000,
    )
    await call(
        hass, "write_guarded", device_id, payload=text_payload("b"), debounce_override_ms=5000
    )
    await call(
        hass,
        "write_guarded",
        device_id,
        led={"rgb_color": [0, 0, 255]},
        payload=text_payload("c"),
        debounce_override_ms=5000,
    )

    await advance(hass, freezer, 6)

    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.write_prepared.await_args.kwargs["led"].rgb == (0, 0, 255)

    await call(
        hass,
        "write_guarded",
        device_id,
        led={},
        payload=text_payload("d"),
        debounce_override_ms=5000,
    )
    await call(
        hass, "write_guarded", device_id, payload=text_payload("e"), debounce_override_ms=5000
    )
    await advance(hass, freezer, 6)
    assert "led" not in tag_writer.write_prepared.await_args.kwargs  # the last call had none


async def test_dry_run_and_duplicates_never_flash(
    hass: HomeAssistant, enable_bluetooth, tag_writer
) -> None:
    await setup_entry(hass, options={CONF_PREVENT_DUPLICATE_SEND: True})
    device_id = device_id_of(hass)

    await call(hass, "write", device_id, dry_run=True, led={})
    await call(hass, "write_guarded", device_id, dry_run=True, led={})
    assert tag_writer.write_prepared.await_count == 0

    await call(hass, "write_guarded", device_id, debounce_override_ms=0)
    response = await respond(hass, "write_guarded", device_id, led={}, debounce_override_ms=0)
    assert response[device_id] == {"status": "duplicate"}
    assert tag_writer.write_prepared.await_count == 1
    assert "led" not in tag_writer.write_prepared.await_args.kwargs


async def test_a_failed_write_keeps_its_led_out_of_the_response(
    hass: HomeAssistant, wolink_entry, tag_writer
) -> None:
    tag_writer.write_result = WriteResult(success=False, error="boom")
    response = await respond(hass, "write", device_id_of(hass), led={})
    assert response[device_id_of(hass)]["status"] == "failed"
    assert "led" not in response[device_id_of(hass)]
