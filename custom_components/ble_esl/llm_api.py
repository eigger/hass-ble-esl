"""LLM API: lets an AI agent (for example through Home Assistant's MCP Server) list
the BLE ESL tags and draw on them.

The tools do the work through the same guarded write path as the
`ble_esl.write_guarded` action, in an untrusted rendering mode (see
safe_images): the agent's content may have been steered by text it read
elsewhere, so it gets no local files and only public https images.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
    llm,
)
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.json import JsonObjectType
from imagespec.registry import get_spec, known_types
from imagespec.spec import COMMON_FIELDS, UNSET
from imagespec.validate import validate
import voluptuous as vol

from .const import CONF_MODEL, DEFAULT_MODEL, DOMAIN
from .device import resolve_preset
from .payload_limits import ALLOWED_TYPES, validate_untrusted_payload
from .renderer import PALETTES, oriented_preset
from .safe_images import validate_dlimg_url
from .services import (
    WriteFailed,
    WriteOutcome,
    async_write_entry,
    async_write_guarded_entry,
)
from .types import BleEslConfigEntry

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.10 describes tools to MCP clients, and a tool that declares
# nothing counts as writing. The MCP Server's read-only mode keeps only read-only tools.
_READ_ONLY_ANNOTATIONS = (
    llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)
    if hasattr(llm, "ToolAnnotations")
    else None
)

API_ID = DOMAIN
API_NAME = "BLE ESL"

MIN_DRY_RUN_INTERVAL_S = 5.0
"""Least time between two dry runs for the same tag (each renders in a child process)."""
MIN_WRITE_INTERVAL_S = 30.0
"""Least time between two LLM writes to the same tag (an e-paper refresh is slow and wears the panel)."""
WAIT_TIMEOUT_S = 45.0
"""How long write_tag waits for the transfer before answering `in_progress`."""
BACKGROUNDS = ("white", "black", "red", "yellow")

# When the answer is not "the image is on the tag", what it means and what to do.
_STATUS_NOTES = {
    "duplicate": "The tag already shows this exact image; nothing was sent.",
    "locked": "The tag's Write Lock switch is on; nothing was sent. A person has to turn it off.",
    "dropped": "A newer write to this tag replaced this one before it was sent.",
    "preview": "dry_run: rendered only (see the tag's preview image); nothing was sent.",
}
# Statuses where nothing reached the tag, so the rate limit is not used up.
_NOT_SENT = frozenset({"duplicate", "locked", "dropped", "preview", "error"})

_WRITES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_writes")
"""entry_id -> time.monotonic() of the last LLM write to that tag."""

_DRY_RUNS: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_dry_runs")
"""entry_id -> time.monotonic() of the last dry run of that tag."""

API_PROMPT = (
    "BLE ESL e-paper tags: call list_tags for the tags and their size and colors, "
    "get_payload_guide before writing a payload, then write_tag. "
    "Use dry_run to check a design first. A refresh takes 10-60 s and each tag accepts "
    f"one write per {int(MIN_WRITE_INTERVAL_S)} s."
)


def async_setup_llm_api(hass: HomeAssistant) -> None:
    """Register the API once per Home Assistant instance."""
    llm.async_register_api(hass, BleEslLLMAPI(hass=hass, id=API_ID, name=API_NAME))


class BleEslLLMAPI(llm.API):
    """The BLE ESL tools, offered to LLM agents."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[ListTagsTool(), PayloadGuideTool(), WriteTagTool()],
            # The serializer Home Assistant's own Assist API uses: it returns the
            # "unsupported" marker of whichever schema converter the MCP Server has.
            custom_serializer=llm.selector_serializer,
        )


async def _require_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Only an administrator may use the tools.

    Home Assistant checks admin only for the API-specific MCP endpoint, not
    the generic one, and a payload can make the integration fetch images and
    change what every user sees, so the tools check for themselves.
    """
    context = llm_context.context
    user = None
    if context is not None and context.user_id:
        user = await hass.auth.async_get_user(context.user_id)
    if user is None or not user.is_active or not user.is_admin:
        raise HomeAssistantError("The BLE ESL tools are available to administrators only.")


# ── Tags ─────────────────────────────────────────────────────────────────


def _loaded_entries(hass: HomeAssistant) -> list[BleEslConfigEntry]:
    return list(hass.config_entries.async_loaded_entries(DOMAIN))


def _device_of(hass: HomeAssistant, entry: BleEslConfigEntry) -> dr.DeviceEntry | None:
    return dr.async_get(hass).async_get(entry.runtime_data.device_id)


def _device_name(hass: HomeAssistant, entry: BleEslConfigEntry) -> str:
    device = _device_of(hass, entry)
    return (device and (device.name_by_user or device.name)) or entry.title


def _area_name(hass: HomeAssistant, device: dr.DeviceEntry | None) -> str | None:
    if device is None or device.area_id is None:
        return None
    area = ar.async_get(hass).async_get_area(device.area_id)
    return area.name if area else None


def _label_names(hass: HomeAssistant, device: dr.DeviceEntry | None) -> list[str]:
    if device is None:
        return []
    registry = lr.async_get(hass)
    names = []
    for label_id in sorted(device.labels):
        label = registry.async_get_label(label_id)
        names.append(label.name if label else label_id)
    return names


def _entity_state(
    hass: HomeAssistant, device_id: str, domain: str, device_class: str
) -> str | None:
    """The state of the device's entity of this domain and device class."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_device(registry, device_id):
        if entity.domain != domain:
            continue
        if (entity.device_class or entity.original_device_class) != device_class:
            continue
        state = hass.states.get(entity.entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        return state.state
    return None


def _number(value: str | None) -> float | int | None:
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return int(number) if number.is_integer() else round(number, 2)


def _last_write(entry: BleEslConfigEntry) -> dict[str, Any] | None:
    """A short account of the last write attempt, from blesession's report."""
    report = entry.runtime_data.reports.last
    if not report:
        return None
    summary: dict[str, Any] = {"success": bool(report.get("success"))}
    for key in ("skipped", "error"):
        if report.get(key) is not None:
            summary[key] = report[key]
    return summary


def tag_info(hass: HomeAssistant, entry: BleEslConfigEntry) -> dict[str, Any]:
    """What an agent needs to know about one tag."""
    data = entry.runtime_data
    options = {**entry.data, **entry.options}
    # As a write resolves it: the configured model refined by the last advertisement.
    preset = resolve_preset(
        hass, data.protocol, data.address, options.get(CONF_MODEL, DEFAULT_MODEL)
    ).preset
    device = _device_of(hass, entry)
    battery = _number(_entity_state(hass, data.device_id, "sensor", "battery"))
    info: dict[str, Any] = {
        "address": data.address,
        "label": data.label,
        "name": _device_name(hass, entry),
        "device_id": data.device_id,
        "area": _area_name(hass, device),
        "labels": _label_names(hass, device),
        "model": preset.model_name,
        "width": preset.width,
        "height": preset.height,
        "colors": preset.colors,
        "palette": PALETTES.get(preset.colors, ["black", "white", "red", "yellow"]),
        "connected": data.connectivity_coordinator.data is True,
        "battery_percent": battery,
        "write_lock": data.write_lock,
        "last_write": _last_write(entry),
    }
    return {key: value for key, value in info.items() if value not in (None, [])}


def _matches(hass: HomeAssistant, entry: BleEslConfigEntry, query: str) -> bool:
    device = _device_of(hass, entry)
    haystack = [
        entry.runtime_data.address,
        entry.runtime_data.label,
        _device_name(hass, entry),
        _area_name(hass, device) or "",
        *_label_names(hass, device),
    ]
    return any(query in text.lower() for text in haystack)


def _compact(address: str) -> str:
    return address.replace(":", "").replace("-", "").strip().upper()


def resolve_tag(hass: HomeAssistant, tag: str) -> BleEslConfigEntry:
    """The one loaded tag that `tag` names: address, label id, device id or device name.

    An exact match on one of those wins; failing that, a name that contains the
    text. Several matches or none is an error that lists the candidates.
    """
    entries = _loaded_entries(hass)
    wanted = tag.strip()
    lowered = wanted.lower()

    def exact(entry: BleEslConfigEntry) -> bool:
        data = entry.runtime_data
        return (
            _compact(data.address) == _compact(wanted)
            or data.label.lower() == lowered
            or data.device_id == wanted
            or _device_name(hass, entry).lower() == lowered
        )

    found = [entry for entry in entries if exact(entry)]
    if not found and lowered:
        found = [entry for entry in entries if lowered in _device_name(hass, entry).lower()]
    if len(found) == 1:
        return found[0]

    def describe(entry: BleEslConfigEntry) -> str:
        data = entry.runtime_data
        return f"{_device_name(hass, entry)} (address {data.address}, label {data.label})"

    if found:
        raise HomeAssistantError(
            f"{wanted!r} matches several tags; use an address: "
            + "; ".join(describe(entry) for entry in found)
        )
    available = "; ".join(describe(entry) for entry in entries) or "none loaded"
    raise HomeAssistantError(f"No tag matches {wanted!r}. Available tags: {available}")


# ── Tools ────────────────────────────────────────────────────────────────


class ListTagsTool(llm.Tool):
    """List the tags with their size and colors."""

    name = "list_tags"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "List the BLE ESL e-paper tags: address, label id, name, area, labels, canvas width/height "
        "in px (with rotate 90/270 the canvas you draw on swaps width and height), colors "
        "(BW, BWR or BWRY) and palette, battery, Write Lock and the last write."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "query", description="Only tags whose name, area, label or address contains this"
            ): cv.string
        }
    )

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        query = args.get("query", "").strip().lower()
        entries = [
            entry for entry in _loaded_entries(hass) if not query or _matches(hass, entry, query)
        ]
        tags = [tag_info(hass, entry) for entry in entries]
        tags.sort(key=lambda tag: (str(tag.get("name", "")).lower(), tag["address"]))
        return {"tags": tags}


# Element types worth a line in the guide, with the keys most used (checked
# against imagespec's own specs at run time, so nothing here can drift).
_GUIDE_ELEMENTS: dict[str, tuple[str, ...]] = {
    "text": ("x", "y", "value", "size", "color", "anchor", "align", "max_width", "font"),
    "text_fit": ("x", "y", "width", "height", "value", "fit", "size", "min_size", "max_lines"),
    "multiline": ("x", "value", "delimiter", "offset_y", "start_y", "size", "color"),
    "rectangle": ("x_start", "y_start", "x_end", "y_end", "fill", "outline", "width", "radius"),
    "circle": ("x", "y", "radius", "fill", "outline", "width"),
    "line": ("x_start", "x_end", "y_start", "y_end", "fill", "width"),
    "icon": ("x", "y", "value", "size", "color"),
    "dlimg": ("x", "y", "url", "xsize", "ysize", "mode", "rotate"),
    "qrcode": ("x", "y", "data", "boxsize", "border"),
    "progress_bar": ("x_start", "y_start", "x_end", "y_end", "progress", "fill", "show_percentage"),
    "table": ("x", "y", "columns", "rows", "font_size"),
}
_GUIDE_RULES = (
    "payload = JSON list of elements, drawn in order (later ones on top). Every element has "
    "`type`; x and y are pixels from the top-left of the canvas (width x height from list_tags). "
    "With rotate 90 or 270 the canvas you draw on is height x width; the tag still shows the result.",
    "Colors: names white, black, red, yellow (also green, blue, orange; and #RRGGBB). The tag "
    "shows only its palette (BW: black/white; BWR adds red; BWRY adds yellow); anything else "
    "is mapped to the nearest color. `background` sets the canvas color.",
    "Text: default font supports Latin and Korean. `size` is px; anchor like `lt` (left-top), "
    "`mm` (center), `rt`. Long text is not wrapped unless `max_width` is set, and is clipped at "
    "the canvas edge; use text_fit to shrink or wrap into a box.",
    "Icons: `icon` value `mdi:name` (Material Design Icons) or `fa:name` (Font Awesome Free).",
    "Images: dlimg `url` must be https:// or a data: URL; xsize/ysize resize it, mode fit "
    "(letterbox), fill (crop) or stretch. Local files and http are refused.",
    "Containers: `group` / `stack` (also `row`, `column`) hold child `elements`. "
    "An element can take `visible: false`. Use write_tag dry_run to check, then write.",
)


def _field_label(field: Any) -> str:
    label = field.name + ("*" if field.required else "")
    if field.enum:
        label += "=" + "|".join(str(value) for value in field.enum)
    elif field.default is not UNSET and field.default is not None:
        label += f"={field.default}"
    return label


def _guide_lines() -> list[str]:
    """One line per common element type, built from the installed imagespec."""
    lines = []
    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        if spec is None:
            continue
        fields = [spec.field(key) for key in keys]
        lines.append(f"{name}: " + ", ".join(_field_label(f) for f in fields if f is not None))
    return lines


def _element_reference(name: str) -> dict[str, Any]:
    """The full field list of one element type."""
    spec = get_spec(name)
    if spec is None or name not in ALLOWED_TYPES:
        raise HomeAssistantError(
            f"Unknown or disallowed element type {name!r}. Allowed: "
            + ", ".join(sorted(ALLOWED_TYPES & set(known_types())))
        )
    fields = []
    for field in (*spec.fields, *(f for f in COMMON_FIELDS if f.name in ("visible", "dither"))):
        item: dict[str, Any] = {"name": field.name, "kind": field.kind}
        if field.required:
            item["required"] = True
        if field.enum:
            item["values"] = list(field.enum)
        if field.default is not UNSET:
            item["default"] = field.default
        if field.doc:
            item["doc"] = field.doc
        fields.append(item)
    return {"type": spec.name, "aliases": list(spec.names[1:]), "doc": spec.doc, "fields": fields}


class PayloadGuideTool(llm.Tool):
    """How to write a payload."""

    name = "get_payload_guide"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "Rules and the main elements of a write_tag payload. Pass `element` for the full "
        "options of one type."
    )
    parameters = vol.Schema(
        {vol.Optional("element", description="Element type, for example text"): cv.string}
    )

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        if element := args.get("element", "").strip():
            return _element_reference(element)
        return {
            "rules": list(_GUIDE_RULES),
            "elements": _guide_lines(),
            "legend": "* required; =value is the default or the allowed values",
            "all_types": sorted(ALLOWED_TYPES & set(known_types())),
            "example": [
                {
                    "type": "rectangle",
                    "x_start": 0,
                    "y_start": 0,
                    "x_end": 99,
                    "y_end": 30,
                    "fill": "black",
                },
                {"type": "text", "x": 6, "y": 4, "value": "Milk", "size": 22, "color": "white"},
            ],
        }


def _payload_issues(payload: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(errors, warnings) from imagespec's own validation of the payload."""
    errors, warnings = [], []
    for issue in validate(payload):
        # A key no element reads is ignored by the renderer: tell, do not refuse.
        (warnings if "unknown key" in issue.message else errors).append(str(issue))
    return errors, warnings


def _check_image(image: str) -> None:
    """`image` is an https URL or an inline image."""
    lowered = image.strip().lower()
    if lowered.startswith("data:") and not lowered.startswith("data:image/"):
        raise HomeAssistantError("image: a data: URL must be an image (data:image/...;base64,...)")
    try:
        validate_dlimg_url(image, decode=True)
    except ValueError as err:
        raise HomeAssistantError(f"image: {err}") from err


class WriteTagTool(llm.Tool):
    """Send content to a tag."""

    name = "write_tag"
    integration = DOMAIN
    description = (
        "Draw on a tag's e-paper display. Give exactly one of `payload` (a list of drawing "
        "elements; see get_payload_guide) or `image` (https URL or data:image/...;base64 URL, "
        "scaled to fit the canvas). Sizes and colors come from list_tags. `dry_run` only renders. "
        "`mode` guarded (default, like ble_esl.write_guarded) skips the send when the tag's Write "
        "Lock is on or, when the tag's Prevent Duplicate Send option is on, the image is unchanged; "
        "`write` (like ble_esl.write) always sends. "
        f"One write per tag per {int(MIN_WRITE_INTERVAL_S)} s. Statuses: written, failed, "
        "duplicate, locked, dropped, preview, in_progress (the write continues; check list_tags)."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "tag", description="Address, label id, device name or device_id from list_tags"
            ): cv.string,
            vol.Optional("payload", description="Drawing elements"): [dict],
            vol.Optional("image", description="https URL or data:image/...;base64 URL"): cv.string,
            vol.Optional("rotate", default=0): vol.All(vol.Coerce(int), vol.In((0, 90, 180, 270))),
            vol.Optional("background", default="white"): vol.In(BACKGROUNDS),
            vol.Optional(
                "mode", default="guarded", description="guarded or write (see description)"
            ): vol.In(("guarded", "write")),
            vol.Optional("dry_run", default=False): cv.boolean,
            vol.Optional(
                "wait", default=True, description="Wait for the transfer to finish"
            ): cv.boolean,
        }
    )

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        entry = resolve_tag(hass, args["tag"])

        has_payload, has_image = "payload" in args, "image" in args
        if has_payload == has_image:
            raise HomeAssistantError("Give exactly one of `payload` or `image`.")

        data = entry.runtime_data
        options = {**entry.data, **entry.options}
        preset = resolve_preset(
            hass, data.protocol, data.address, options.get(CONF_MODEL, DEFAULT_MODEL)
        ).preset
        canvas = oriented_preset(preset, args["rotate"])
        warnings: list[str] = []

        if has_image:
            await hass.async_add_executor_job(_check_image, args["image"])
            payload: list[dict[str, Any]] = [
                {
                    "type": "dlimg",
                    "x": 0,
                    "y": 0,
                    "xsize": canvas.width,
                    "ysize": canvas.height,
                    "url": args["image"].strip(),
                    "mode": "fit",
                }
            ]
        else:
            payload = args["payload"]
            if not payload:
                raise HomeAssistantError("payload is empty; add at least one element.")
            try:
                # Decodes inline images: not on the event loop.
                await hass.async_add_executor_job(
                    validate_untrusted_payload, payload, True, (canvas.width, canvas.height)
                )
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
            errors, warnings = _payload_issues(payload)
            if errors:
                raise HomeAssistantError(
                    "Invalid payload: " + "; ".join(errors[:10]) + " (see get_payload_guide)"
                )

        dry_run = args["dry_run"]
        writes = hass.data.setdefault(_WRITES, {})
        previous = writes.get(entry.entry_id)
        mine: float | None = None
        if dry_run:
            dry_runs = hass.data.setdefault(_DRY_RUNS, {})
            last_dry = dry_runs.get(entry.entry_id)
            if last_dry is not None:
                wait_s = last_dry + MIN_DRY_RUN_INTERVAL_S - time.monotonic()
                if wait_s > 0:
                    raise HomeAssistantError(f"Retry the dry run after {int(wait_s) + 1} seconds.")
            dry_runs[entry.entry_id] = time.monotonic()
        else:
            if previous is not None:
                wait_s = previous + MIN_WRITE_INTERVAL_S - time.monotonic()
                if wait_s > 0:
                    raise HomeAssistantError(
                        f"Tag {data.address} was written to moments ago; "
                        f"retry after {int(wait_s) + 1} seconds."
                    )
            mine = writes[entry.entry_id] = time.monotonic()

        write_data = {
            "payload": payload,
            "rotate": args["rotate"],
            "background": args["background"],
            "dry_run": dry_run,
        }
        mode = args["mode"]
        task = hass.async_create_background_task(
            self._write(hass, entry, write_data, mode, (mine, previous), canvas, warnings),
            name=f"ble_esl llm write {data.address}",
        )
        task.add_done_callback(_log_task_failure)
        if not args["wait"]:
            return {"status": "in_progress", "tag": data.address, **_canvas(canvas)}

        # asyncio.wait leaves the task running when it times out or when this
        # call is cancelled, so the write continues either way.
        await asyncio.wait({task}, timeout=WAIT_TIMEOUT_S)
        if not task.done():
            return {
                "status": "in_progress",
                "tag": data.address,
                "note": "Still transferring; check list_tags for the result.",
                **_canvas(canvas),
            }
        result = task.result()
        if result["status"] == "error":
            raise HomeAssistantError(result["error"])
        return result

    async def _write(
        self,
        hass: HomeAssistant,
        entry: BleEslConfigEntry,
        write_data: dict[str, Any],
        mode: str,
        stamps: tuple[float | None, float | None],
        canvas: Any,
        warnings: list[str],
    ) -> dict[str, Any]:
        """Run the guarded write; the answer is always a dict (`error` status for a refusal)."""
        address = entry.runtime_data.address
        try:
            if mode == "write":
                outcome = await async_write_entry(hass, entry, write_data, untrusted=True)
            else:
                outcome = await async_write_guarded_entry(
                    hass, entry, write_data, untrusted=True, debounce_ms=0
                )
        except WriteFailed as err:
            outcome = err.outcome
        except HomeAssistantError as err:
            _refund(hass, entry, *stamps)
            _LOGGER.warning("LLM write to %s was refused: %s", address, err)
            return {"status": "error", "error": str(err)}
        except Exception as err:
            _refund(hass, entry, *stamps)
            _LOGGER.exception("LLM write to %s failed unexpectedly", address)
            return {"status": "error", "error": f"{type(err).__name__}: {err}"}
        if outcome.status in _NOT_SENT:
            _refund(hass, entry, *stamps)
        return _result(address, outcome, canvas, warnings)


def _refund(
    hass: HomeAssistant, entry: BleEslConfigEntry, mine: float | None, previous: float | None
) -> None:
    """Nothing reached the tag: give back the rate limit this call took.

    Only while the tag still holds this call's own timestamp; a newer write's
    is left alone (and a dry run, which took none, gives nothing back).
    """
    writes = hass.data.setdefault(_WRITES, {})
    if mine is None or writes.get(entry.entry_id) != mine:
        return
    if previous is None:
        del writes[entry.entry_id]
    else:
        writes[entry.entry_id] = previous


def _canvas(canvas: Any) -> dict[str, Any]:
    return {"canvas": {"width": canvas.width, "height": canvas.height}}


def _result(
    address: str, outcome: WriteOutcome, canvas: Any, warnings: list[str]
) -> dict[str, Any]:
    result: dict[str, Any] = {"status": outcome.status, "tag": address}
    if outcome.attempts is not None:
        result["attempts"] = outcome.attempts
    if outcome.duration_s is not None:
        result["duration_s"] = outcome.duration_s
    if outcome.error:
        result["error"] = outcome.error
    if note := _STATUS_NOTES.get(outcome.status):
        result["note"] = note
    result.update(_canvas(canvas))
    if warnings:
        result["warnings"] = warnings[:10]
    return result


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    """Retrieve a background write's exception so it is logged, not left unretrieved."""
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.error("LLM write failed unexpectedly", exc_info=err)
