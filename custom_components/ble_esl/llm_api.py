"""LLM API: lets an AI agent (for example through Home Assistant's MCP Server) list
the BLE ESL tags and draw on them.

The tools do the work through the same write paths as the `ble_esl.write`
(default) and `ble_esl.write_guarded` actions, in an untrusted rendering mode (see
untrusted_render and `imagespec.untrusted`): the agent's content may have been steered by text it read
elsewhere, so it gets no local files and only public https images.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial, wraps
from io import BytesIO
import json
import logging
import re
import time
from typing import Any, Concatenate

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
    llm,
)
from homeassistant.helpers.template import Template
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.json import JsonObjectType
from imagespec.colors import NAMED_COLORS
from imagespec.registry import get_spec, known_types
from imagespec.spec import COMMON_FIELDS, UNSET
from imagespec.untrusted import (
    ALLOWED_TYPES,
    PALETTES,
    decode_data_url,
    validate_dlimg_url,
    validate_untrusted_payload,
)
from imagespec.validate import validate
from jinja2 import TemplateSyntaxError, nodes as jinja_nodes
from PIL import Image
import voluptuous as vol

from .const import CONF_MODEL, DEFAULT_MODEL, DOMAIN
from .designer import forecast_steps
from .designer.export import automation_draft, dump_yaml, export_yaml, plain, template_syntax
from .device import resolve_preset
from .renderer import oriented_preset
from .services import (
    WriteFailed,
    WriteOutcome,
    async_write_entry,
    async_write_guarded_entry,
)
from .types import BleEslConfigEntry
from .untrusted_render import POLICY

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.10 describes tools to MCP clients, and a tool that declares
# nothing counts as writing. The MCP Server's read-only mode keeps only read-only tools.
_READ_ONLY_ANNOTATIONS = (
    llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)
    if hasattr(llm, "ToolAnnotations")
    else None
)

# Home Assistant is deprecating tools that return a bare JSON object (it logs a
# warning, and stops accepting them in 2027.11.0): a tool should return an
# `llm.ToolResult`. That class does not exist in the older releases this integration
# supports (2026.8 and up), so wrap only when it is there and return the plain dict
# otherwise.
# Failures stay HomeAssistantError exceptions, which every version understands.
_ToolResult: Any = getattr(llm, "ToolResult", None)


def _tool_result(data: JsonObjectType) -> Any:
    """The tool's answer in the form this Home Assistant expects."""
    return data if _ToolResult is None else _ToolResult(data=data)


def _returns_tool_result[T: llm.Tool, **P](
    call: Callable[Concatenate[T, P], Awaitable[JsonObjectType]],
) -> Callable[Concatenate[T, P], Awaitable[Any]]:
    """Wrap a tool's async_call, which builds a plain dict, into a ToolResult."""

    @wraps(call)
    async def wrapper(self: T, *args: P.args, **kwargs: P.kwargs) -> Any:
        return _tool_result(await call(self, *args, **kwargs))

    return wrapper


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
    "Use dry_run to check a design first. To have a Home Assistant automation draw on a tag "
    "(with templates and triggers), build and validate it with draft_automation; a person "
    "saves it. A refresh takes 10-60 s and each tag accepts "
    f"one write per {int(MIN_WRITE_INTERVAL_S)} s."
)

MAX_SUMMARY_TAGS = 20
"""Tags named in write_tag's description; the rest are left to list_tags."""
IMAGE_OFF_PALETTE_SHARE = 0.02
"""Share of off-palette pixels in an image above which write_tag warns."""
_INSPECT_SIDE = 128
"""Longest side of the copy used to count off-palette pixels (speed, not accuracy)."""
_MAX_INSPECTED_DLIMGS = 5


def async_setup_llm_api(hass: HomeAssistant) -> None:
    """Register the API once per Home Assistant instance."""
    llm.async_register_api(hass, BleEslLLMAPI(hass=hass, id=API_ID, name=API_NAME))


class BleEslLLMAPI(llm.API):
    """The BLE ESL tools, offered to LLM agents."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        # MCP clients mostly see tool descriptions only (not the prompt), so the
        # tags go in write_tag's description (and not in the prompt, which an Assist
        # agent would then get twice). The shared /api/mcp endpoint is open to every user:
        # names and addresses are listed for administrators only.
        summary = ""
        if await _is_admin(self.hass, llm_context):
            summary = _tag_summary(self.hass)
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[
                ListTagsTool(),
                PayloadGuideTool(),
                WriteTagTool(summary),
                DraftAutomationTool(),
            ],
            # The serializer Home Assistant's own Assist API uses: it returns the
            # "unsupported" marker of whichever schema converter the MCP Server has.
            custom_serializer=llm.selector_serializer,
        )


async def _is_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> bool:
    """Whether the caller is an active administrator."""
    context = llm_context.context
    user = None
    if context is not None and context.user_id:
        user = await hass.auth.async_get_user(context.user_id)
    return user is not None and user.is_active and user.is_admin


async def _require_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Only an administrator may use the tools.

    Home Assistant checks admin only for the API-specific MCP endpoint, not
    the generic one, and a payload can make the integration fetch images and
    change what every user sees, so the tools check for themselves.
    """
    if not await _is_admin(hass, llm_context):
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


def _palette_names(preset: Any) -> list[str]:
    """The color names the tag can show."""
    return PALETTES.get(preset.colors, ["black", "white", "red", "yellow"])


def _sort_tags(tags: list[dict[str, Any]]) -> None:
    tags.sort(key=lambda tag: (str(tag.get("name", "")).lower(), tag["address"]))


def _tag_summary(hass: HomeAssistant) -> str:
    """One compact line naming the loaded tags with size and palette, or "" if none.

    Never raises: a tag whose info cannot be built is left out.
    """
    tags = []
    for entry in _loaded_entries(hass):
        try:
            tags.append(tag_info(hass, entry))
        except Exception:
            _LOGGER.debug("No summary for tag %s", entry.title, exc_info=True)
    _sort_tags(tags)
    parts = [
        f"{tag.get('name', tag['address'])} ({tag['address']}) {tag['width']}x{tag['height']} "
        f"{tag['colors']} {'/'.join(tag['palette'])}"
        for tag in tags[:MAX_SUMMARY_TAGS]
    ]
    if not parts:
        return ""
    if len(tags) > MAX_SUMMARY_TAGS:
        parts.append(f"{len(tags) - MAX_SUMMARY_TAGS} more: call list_tags")
    return "Tags: " + "; ".join(parts)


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
        "palette": _palette_names(preset),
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

    @_returns_tool_result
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
        _sort_tags(tags)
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
    "(letterbox), fill (crop) or stretch. Local files and http are refused. An image you "
    "generate should already be xsize x ysize and use only the tag's palette colors as flat "
    "fills (no gradients, anti-aliasing or photo shading), or it is snapped to the nearest "
    "palette color.",
    "Containers: `group` / `stack` (also `row`, `column`) hold child `elements`. "
    "An element can take `visible: false`. Use write_tag dry_run to check, then write.",
    "Automations: write_tag takes plain values only. In an automation, a plain value (text, "
    "number, color) may be a Jinja template, e.g. value `{{ states('sensor.temp') }} C`, "
    "rendered each time it runs. Templates are not allowed in `type`, `elements`, `url`, any "
    "value of a dlimg, or in keys. draft_automation only previews simple templates (states, "
    "attributes, basic filters, no regex, `*`, `**` or `%`); others are kept as written but "
    "not checked. Values that exist only at run time (trigger, this, "
    "variables, action responses) are not previewed. The action is `action: ble_esl.write` (or "
    "`ble_esl.write_guarded`) with `target: {device_id: <tag device_id>}` and `data: "
    "{payload: [...], rotate, background}`. Use draft_automation to render the templates "
    "against current states, validate the payload and the automation and get the YAML; a "
    "person reads and saves it (Settings > Automations > Edit in YAML).",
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

    @_returns_tool_result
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
        validate_dlimg_url(image, decode=True, policy=POLICY)
    except ValueError as err:
        raise HomeAssistantError(f"image: {err}") from err


def _fit_size(size: tuple[int, int], box: tuple[int, int]) -> tuple[int, int]:
    """The size `size` is scaled to inside `box`, keeping its aspect ratio."""
    scale = min(box[0] / size[0], box[1] / size[1])
    return max(1, round(size[0] * scale)), max(1, round(size[1] * scale))


def _inspect_data_image(
    url: Any,
    palette: list[str],
    background: str,
    target: tuple[int, int] | None,
    *,
    mode: str = "fit",
    rotate: float = 0,
) -> list[str]:
    """Warnings about an inline image that will be resized or recolored; [] for anything else.

    `target` is the size it is drawn at (None: unknown, skip the size check).
    `mode` and `rotate` are the dlimg's own: rotation happens before resizing.
    Validation has already run, so a decode problem here just means no warning.
    Blocking (decodes the image): run in an executor.
    """
    if not isinstance(url, str) or not url.strip().lower().startswith("data:"):
        return []
    try:
        with Image.open(BytesIO(decode_data_url(url.strip()))) as source:
            size = source.size
            lossy = source.format == "JPEG"
            # Shrink before converting (JPEGs decode at reduced size). Nearest-neighbour
            # keeps exact colors, so a flat drawing stays flat.
            source.thumbnail((_INSPECT_SIDE, _INSPECT_SIDE), Image.Resampling.NEAREST)
            rgba = source.convert("RGBA")
        warnings: list[str] = []
        if rotate % 90 == 0 and rotate % 180 != 0:
            size = (size[1], size[0])  # imagespec rotates the source before resizing
        if target is not None and rotate % 90 == 0 and size != target:
            w, h = size
            if w * target[1] == h * target[0]:
                fitted = f"it will be resized to {target[0]}x{target[1]}"
            elif mode in ("fit", "contain"):
                fit = _fit_size(size, target)
                fitted = f"it will be fitted to {fit[0]}x{fit[1]} with empty bars"
            elif mode == "fill":
                fitted = f"it will be scaled and cropped to {target[0]}x{target[1]}"
            else:
                fitted = f"it will be stretched to {target[0]}x{target[1]}"
            warnings.append(
                f"The image is {w}x{h} but the target is {target[0]}x{target[1]}; {fitted}."
            )
        base = Image.new("RGBA", rgba.size, NAMED_COLORS.get(background, NAMED_COLORS["white"]))
        flat = Image.alpha_composite(base, rgba).convert("RGB")
        exact = {tuple(NAMED_COLORS[name][:3]) for name in palette}
        pixels = flat.width * flat.height
        colors = flat.getcolors(maxcolors=pixels) or []
        off = sum(count for count, color in colors if color not in exact)
        if pixels and off / pixels > IMAGE_OFF_PALETTE_SHARE:
            warnings.append(
                f"{round(100 * off / pixels)}% of the image's pixels are not exactly "
                f"{', '.join(palette)} (gradients, anti-aliasing or other colors); "
                "they will be snapped to the nearest palette color."
            )
        if warnings:
            where = f" at {target[0]}x{target[1]}" if target is not None else ""
            if lossy and len(warnings) > 0 and "not exactly" in warnings[-1]:
                warnings[-1] += " JPEG cannot keep exact colors."
            warnings[-1] += f" Redraw{where} using only {', '.join(palette)}, saved as PNG."
        return warnings
    except Exception:
        _LOGGER.debug("Could not inspect the image", exc_info=True)
        return []


def _dlimgs(elements: Any) -> list[dict[str, Any]]:
    """dlimg elements in a payload, nested containers included."""
    found: list[dict[str, Any]] = []
    if not isinstance(elements, list):
        return found
    for element in elements:
        if not isinstance(element, dict):
            continue
        if element.get("type") == "dlimg":
            found.append(element)
        found.extend(_dlimgs(element.get("elements")))
    return found


def _payload_image_warnings(
    payload: list[dict[str, Any]], palette: list[str], background: str
) -> list[str]:
    """Warnings for the first few inline images in a payload (blocking)."""
    warnings: list[str] = []
    for element in _dlimgs(payload)[:_MAX_INSPECTED_DLIMGS]:
        xsize, ysize = element.get("xsize"), element.get("ysize")
        numbers = (int, float)
        target = (
            (round(xsize), round(ysize))
            if isinstance(xsize, numbers) and isinstance(ysize, numbers)
            else None
        )
        rotate = element.get("rotate", 0)
        warnings.extend(
            _inspect_data_image(
                element.get("url"),
                palette,
                background,
                target,
                mode=str(element.get("mode") or "stretch"),  # imagespec's default
                rotate=rotate if isinstance(rotate, int | float) else 0,
            )
        )
    return warnings


class WriteTagTool(llm.Tool):
    """Send content to a tag."""

    name = "write_tag"
    integration = DOMAIN
    description = (
        "Draw on a tag's e-paper display, which shows only 2-4 colors. First get the tag's canvas "
        "width x height and palette (list_tags, or the Tags line below). Give exactly one of "
        "`payload` (a list of drawing elements; see get_payload_guide; preferred for text and "
        "shapes) or `image` (https URL or data:image/...;base64 URL): an image you draw must be "
        "exactly the canvas width x height (swapped for rotate 90/270) and use only the palette "
        "colors as flat fills, no gradients, anti-aliasing or photo shading, or it is letterboxed "
        "and snapped to the nearest palette color. A dlimg in a payload follows the same rule "
        "for its xsize x ysize. "
        "`dry_run` only renders. "
        "`mode` write (default, like ble_esl.write) always sends; `guarded` (like "
        "ble_esl.write_guarded) skips the send when the tag's Write Lock is on or, when the tag's "
        "Prevent Duplicate Send option is on, the image is unchanged. "
        f"One write per tag per {int(MIN_WRITE_INTERVAL_S)} s. Statuses: written, failed, "
        "duplicate, locked, dropped, preview, in_progress (the write continues; check list_tags). "
        "Read the result's `warnings`: they say how to redraw."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "tag",
                description="Address, label id, device name or device_id from list_tags "
                "(look up its width x height and palette first)",
            ): cv.string,
            vol.Optional(
                "payload",
                description="Drawing elements (see get_payload_guide), within the tag's "
                "width x height, in its palette colors",
            ): [dict],
            vol.Optional(
                "image",
                description="https URL or data:image/...;base64 URL. Generate it at exactly the "
                "canvas width x height (swapped for rotate 90/270), only palette colors, flat "
                "fills; anything else is letterboxed and snapped to the nearest palette color",
            ): cv.string,
            vol.Optional(
                "rotate",
                default=0,
                description="Degrees 0/90/180/270; 90 and 270 swap the canvas width and height",
            ): vol.All(vol.Coerce(int), vol.In([0, 90, 180, 270])),
            vol.Optional("background", default="white"): vol.In(list(BACKGROUNDS)),
            vol.Optional(
                "mode", default="write", description="write or guarded (see description)"
            ): vol.In(["write", "guarded"]),
            vol.Optional("dry_run", default=False): cv.boolean,
            vol.Optional(
                "wait", default=True, description="Wait for the transfer to finish"
            ): cv.boolean,
        }
    )

    def __init__(self, tag_summary: str = "") -> None:
        """`tag_summary` (see _tag_summary) is appended to the description."""
        if tag_summary:
            self.description = f"{type(self).description}\n{tag_summary}"

    @_returns_tool_result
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
        palette = _palette_names(preset)

        if has_image:
            await hass.async_add_executor_job(_check_image, args["image"])
            warnings += await hass.async_add_executor_job(
                lambda: _inspect_data_image(
                    args["image"],
                    palette,
                    args["background"],
                    (canvas.width, canvas.height),
                    mode="fit",
                )
            )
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
                    validate_untrusted_payload,
                    payload,
                    True,
                    (canvas.width, canvas.height),
                    POLICY,
                )
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
            errors, warnings = _payload_issues(payload)
            if errors:
                raise HomeAssistantError(
                    "Invalid payload: " + "; ".join(errors[:10]) + " (see get_payload_guide)"
                )
            warnings += await hass.async_add_executor_job(
                _payload_image_warnings, payload, palette, args["background"]
            )

        dry_run = args["dry_run"]
        writes = hass.data.setdefault(_WRITES, {})
        previous = writes.get(entry.entry_id)
        mine: float | None = None
        if dry_run:
            _take_dry_run_slot(hass, entry)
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
            return {
                "status": "in_progress",
                "tag": data.address,
                **_canvas(canvas),
                **_warnings(warnings),
            }

        # asyncio.wait leaves the task running when it times out or when this
        # call is cancelled, so the write continues either way.
        await asyncio.wait({task}, timeout=WAIT_TIMEOUT_S)
        if not task.done():
            return {
                "status": "in_progress",
                "tag": data.address,
                "note": "Still transferring; check list_tags for the result.",
                **_canvas(canvas),
                **_warnings(warnings),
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
        """Run the write; the answer is always a dict (`error` status for a refusal)."""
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


def _take_dry_run_slot(hass: HomeAssistant, entry: BleEslConfigEntry) -> None:
    """Count a dry run of this tag, or refuse (HomeAssistantError) when one ran moments ago."""
    dry_runs = hass.data.setdefault(_DRY_RUNS, {})
    last_dry = dry_runs.get(entry.entry_id)
    if last_dry is not None:
        wait_s = last_dry + MIN_DRY_RUN_INTERVAL_S - time.monotonic()
        if wait_s > 0:
            raise HomeAssistantError(f"Retry the dry run after {int(wait_s) + 1} seconds.")
    dry_runs[entry.entry_id] = time.monotonic()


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


def _warnings(warnings: list[str]) -> dict[str, Any]:
    return {"warnings": warnings[:10]} if warnings else {}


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
    result.update(_warnings(warnings))
    return result


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    """Retrieve a background write's exception so it is logged, not left unretrieved."""
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.error("LLM write failed unexpectedly", exc_info=err)


# ── draft_automation ─────────────────────────────────────────────────────

MAX_TEMPLATES = 50
"""Template strings rendered per call."""
TEMPLATE_TIMEOUT_S = 0.5
"""Longest a single template may render for."""
RENDER_BUDGET_S = 5.0
"""Total time all the templates of one call may take (they render on the event loop)."""
MAX_EVALUATED_CHARS = 1000
"""Longest template source that is evaluated; output can then only grow linearly."""
MAX_PARSED_CHARS = 2000
"""Longest template source that is even parsed."""
MAX_RENDERED_PREVIEW_CHARS = 4000
"""A rendered payload longer than this (as JSON) is left out of the answer."""
_ACTIONS = {"write": "ble_esl.write", "guarded": "ble_esl.write_guarded"}
_UNKNOWN_STATES = ("unknown", "unavailable")
_DATA_FIELDS = frozenset({"data", "values", "items", "rows", "columns", "spans", "dash"})
"""Fields that hold data, where a template may render to a list or an object."""
_STRUCTURE_KEYS = ("type", "elements", "url")
"""Keys of an element that decide what it is and what it loads: never templated."""
_RUNTIME_NAMES = ("trigger", "this")
"""Variables Home Assistant gives every automation run; not known when drafting."""
_MAX_SEPARATOR = 8
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


_NODES = (
    *(
        getattr(jinja_nodes, name)
        for name in [
            "Template",
            "Output",
            "TemplateData",
            "Const",
            "List",
            "Tuple",
            "Dict",
            "Pair",
            "Name",
            "Getattr",
            "Getitem",
            "Slice",
            "Compare",
            "Operand",
            "And",
            "Or",
            "Not",
            "Neg",
            "Pos",
            "CondExpr",
            "Add",
            "Sub",
            "Div",
            "FloorDiv",
            "Concat",
            "If",
            "Filter",
            "Test",
            "Call",
            "Keyword",
        ]
    ),
)
_NODE_LABELS = {
    jinja_nodes.Mul: "`*`",
    jinja_nodes.Pow: "`**`",
    jinja_nodes.Mod: "`%`",
}
_FILTERS = frozenset(
    [
        "float",
        "int",
        "round",
        "default",
        "d",
        "upper",
        "lower",
        "title",
        "capitalize",
        "trim",
        "string",
        "length",
        "count",
        "first",
        "last",
        "join",
        "list",
        "sort",
        "min",
        "max",
        "sum",
        "abs",
        "unique",
        "reverse",
        "bool",
        "timestamp_custom",
        "timestamp_local",
        "timestamp_utc",
        "as_datetime",
        "as_timestamp",
        "as_local",
        "relative_time",
        "time_since",
        "time_until",
        "iif",
        "truncate",
        "select",
        "reject",
        "selectattr",
        "rejectattr",
        "map",
    ]
)
_TESTS = frozenset(
    [
        "defined",
        "undefined",
        "none",
        "number",
        "string",
        "eq",
        "equalto",
        "ne",
        "lt",
        "le",
        "gt",
        "ge",
        "in",
        "is_state",
        "is_state_attr",
        "has_value",
        "is_number",
        "boolean",
        "true",
        "false",
        "sequence",
        "mapping",
        "iterable",
        "even",
        "odd",
        "sameas",
    ]
)
_CALLS = frozenset(
    [
        "states",
        "state_attr",
        "is_state",
        "is_state_attr",
        "has_value",
        "now",
        "utcnow",
        "today_at",
        "as_timestamp",
        "as_datetime",
        "as_local",
        "float",
        "int",
        "bool",
        "min",
        "max",
        "iif",
        "abs",
        "round",
        "area_name",
        "device_attr",
        "state_translated",
        "timestamp_custom",
        "timestamp_local",
        "timestamp_utc",
        "relative_time",
        "time_since",
        "time_until",
        "timedelta",
    ]
)
_METHODS = frozenset(
    [
        "strftime",
        "isoformat",
        "timestamp",
        "total_seconds",
        "items",
        "keys",
        "values",
        "get",
        "lower",
        "upper",
        "strip",
        "split",
        "startswith",
        "endswith",
    ]
)


def _short_text(node: Any) -> bool:
    """A constant string of at most 8 characters."""
    return (
        isinstance(node, jinja_nodes.Const)
        and isinstance(node.value, str)
        and len(node.value) <= _MAX_SEPARATOR
    )


def _unsupported(
    env: Any,
    text: str,
    known: frozenset[str] | set[str] = frozenset(),
    tree: Any = None,
) -> tuple[list[str], list[str]]:
    """(unknown names, what draft_automation does not evaluate) of a template (parse only).

    A template is rendered (and compiled, which already folds constants) on the event
    loop. A regular expression, a repeated string, a huge power or a value that doubles
    on every step can run or allocate there without bound, holding the interpreter lock,
    with no way to stop it. So only a short allowlist of simple constructs, in a short
    template, is ever compiled: with no multiplication, no assignment and no `replace`,
    output can only grow linearly with the source. The rest is kept in the automation
    as written but never evaluated. Syntax errors are left to the renderer.

    A name that is not a Home Assistant global, a runtime name in `known` or defined by
    the template itself is unknown: Home Assistant would raise "is undefined".
    """
    if len(text) > MAX_PARSED_CHARS:
        return [], [f"a template of over {MAX_PARSED_CHARS} characters (too long to check)"]
    try:
        if tree is None:
            tree = env.parse(text)
    except TemplateSyntaxError:
        return [], []
    found: list[str] = []
    unknown: list[str] = []

    def add(reason: str) -> None:
        if reason not in found:
            found.append(reason)

    def named(args: list[Any], allowed: frozenset[str], what: str) -> None:
        for arg in args:
            if not (isinstance(arg, jinja_nodes.Const) and isinstance(arg.value, str)):
                add(f"a computed {what} name")
            elif arg.value not in allowed:
                add(f"the {what} `{arg.value}`")

    all_nodes = list(tree.find_all(jinja_nodes.Node))
    defined = {"loop"} | {
        node.name
        for node in all_nodes
        if isinstance(node, jinja_nodes.Name) and node.ctx in ("store", "param")
    }
    available = defined | set(env.globals) | _CALLS | set(known)
    for node in all_nodes:
        if isinstance(node, jinja_nodes.Test | jinja_nodes.Filter) and (
            node.name in ("defined", "undefined", "default", "d")
        ):
            operand = node.node
            if isinstance(operand, jinja_nodes.Name):
                available.add(operand.name)
    if len(text) > MAX_EVALUATED_CHARS:
        add(f"a template over {MAX_EVALUATED_CHARS} characters")
    for node in all_nodes:
        if not isinstance(node, _NODES):
            add(_NODE_LABELS.get(type(node), type(node).__name__))
        elif isinstance(node, jinja_nodes.Name):
            if node.ctx == "load" and node.name not in available and node.name not in unknown:
                unknown.append(node.name)
        elif isinstance(node, jinja_nodes.Filter):
            if node.name not in _FILTERS:
                add(f"the filter `{node.name}`")
            elif node.name in ("select", "reject"):
                named(node.args[:1], _TESTS, "test")
            elif node.name in ("selectattr", "rejectattr"):
                named(node.args[1:2], _TESTS, "test")
            elif node.name == "map":
                named(node.args[:1], _FILTERS - {"join"}, "filter")
                if len(node.args) > 1 or any(kw.key != "attribute" for kw in node.kwargs):
                    add("extra arguments to `map`")
            elif node.name == "join" and (
                (node.args and not _short_text(node.args[0]))
                or any(kw.key == "d" and not _short_text(kw.value) for kw in node.kwargs)
            ):
                add("`join` with a separator that is not a short constant")
        elif isinstance(node, jinja_nodes.Test):
            if node.name not in _TESTS:
                add(f"the test `{node.name}`")
        elif isinstance(node, jinja_nodes.Call):
            target = node.node
            if isinstance(target, jinja_nodes.Name) and target.name in _CALLS:
                continue
            if isinstance(target, jinja_nodes.Getattr) and target.attr in _METHODS:
                continue
            label = getattr(target, "name", None) or getattr(target, "attr", None)
            add(f"a call to `{label}`" if label else "a call")
    return unknown, found


def _validation_copy(
    env: Any, automation: dict[str, Any], drop_payload: bool
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Replace unsafe expressions before HA validation and report every replacement."""
    warnings: list[str] = []
    errors: list[str] = []

    payload = automation["actions"][-1]["data"]["payload"]

    def neutralize(value: Any, path: str, in_payload: bool = False) -> Any:
        if value is payload:
            if drop_payload:
                return []  # Replaced anyway; nothing in it is worth reporting.
            in_payload = True
        if isinstance(value, str) and template_syntax(value):
            tree = None
            if len(value) <= MAX_PARSED_CHARS:
                try:
                    tree = env.parse(value)
                except TemplateSyntaxError:
                    return value  # Home Assistant reports syntax errors.
            _, reasons = _unsupported(env, value, tree=tree)
            if reasons:
                # Parsing is safe; compiling could evaluate constant expressions. Check
                # filter and test names without compiling or evaluating the expression.
                if tree is not None:
                    for node in tree.find_all((jinja_nodes.Filter, jinja_nodes.Test)):
                        registry = (
                            env.filters if isinstance(node, jinja_nodes.Filter) else env.tests
                        )
                        if node.name not in registry:
                            kind = "filter" if isinstance(node, jinja_nodes.Filter) else "test"
                            errors.append(f"{path}: unknown {kind} `{node.name}`")
                if not in_payload:  # The renderer already warns about payload templates.
                    warnings.append(
                        f"{path}: original template was not checked by Home Assistant "
                        f"validation ({', '.join(reasons)}); review it"
                    )
                return "{{ 0 }}"
            return value
        if isinstance(value, list):
            return [
                neutralize(item, f"{path}[{index}]", in_payload) for index, item in enumerate(value)
            ]
        if isinstance(value, dict):
            result: dict[Any, Any] = {}
            reserved = set(value)
            for index, (key, item) in enumerate(value.items()):
                key_path = f"{path}.[key {key!r}]" if path else f"[key {key!r}]"
                checked = neutralize(key, key_path, in_payload) if isinstance(key, str) else key
                if checked != key:
                    checked = f"__unchecked_key_{index}__"
                    while checked in reserved or checked in result:
                        checked += "_"
                result[checked] = neutralize(
                    item, f"{path}.{key}" if path else str(key), in_payload
                )
            return result
        return value

    return neutralize(automation, ""), errors, warnings


def _template_policy(value: Any, path: str = "payload") -> list[str]:
    """Errors for templates the saved automation must not contain (raw payload).

    The saved automation runs in trusted mode (local image files are allowed), and
    Home Assistant renders templates in every string, dict keys included. So a
    template may not choose what an element is (`type`, `elements`), what it loads
    (`url`; for a dlimg, no value at all) or be a key.
    """
    errors: list[str] = []
    if isinstance(value, list):
        for index, item in enumerate(value):
            errors += _template_policy(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        kind = value.get("type")
        element = "type" in value
        dlimg = kind == "dlimg"
        for key, item in value.items():
            here = f"{path}.{key}"
            if template_syntax(key):
                errors.append(f"{path}: templates are not allowed in a key ({key!r})")
            if element and key in _STRUCTURE_KEYS and template_syntax(item):
                errors.append(f"{here}: templates are not allowed in `{key}` of an element")
            elif dlimg and template_syntax(item):
                errors.append(f"{here}: templates are not allowed anywhere in a dlimg element")
            errors += _template_policy(item, here)
    return errors


class _Stub:
    """Stands in for a value that only exists while the automation runs.

    Permissive: attribute and item access, calls, iteration, comparison and
    arithmetic answer another stub (or an empty or false value) instead of raising,
    so an error left in a template is a real one. `touched` records the use, so the
    template's result is known not to be real.
    """

    def __init__(self, touched: list[int]) -> None:
        self._touched = touched

    def _use(self, *args: Any, **kwargs: Any) -> _Stub:
        self._touched.append(1)
        return _Stub(self._touched)

    def _no(self, *args: Any, **kwargs: Any) -> bool:
        self._touched.append(1)
        return False

    def __getattr__(self, name: str) -> _Stub:
        if name.startswith("_"):
            raise AttributeError(name)
        return self._use()

    __getitem__ = __call__ = _use
    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = _use
    __truediv__ = __rtruediv__ = __floordiv__ = __rfloordiv__ = __mod__ = __rmod__ = _use
    __pow__ = __rpow__ = __neg__ = __pos__ = __abs__ = _use
    __eq__ = __ne__ = __lt__ = __le__ = __gt__ = __ge__ = __contains__ = __bool__ = _no
    __hash__ = object.__hash__

    def __iter__(self) -> Any:
        self._touched.append(1)
        return iter(())

    def __len__(self) -> int:
        self._touched.append(1)
        return 0

    def __float__(self) -> float:
        self._touched.append(1)
        return 0.0

    def __int__(self) -> int:
        self._touched.append(1)
        return 0

    def __str__(self) -> str:
        self._touched.append(1)
        return ""


def _unstub(value: Any) -> Any:
    if isinstance(value, _Stub):
        return ""
    if isinstance(value, list | tuple):
        return [_unstub(item) for item in value]
    if isinstance(value, dict):
        return {key: _unstub(item) for key, item in value.items()}
    return value


class _Renderer:
    """Renders the templates of a payload against the current states, nothing else.

    Every problem goes to `errors` or `warnings` with the path of the string, so an
    agent sees them all at once. Values only known while the automation runs
    (`trigger`, `this`, `variables`, action responses) are stubs: the template
    renders to an empty string and a warning says so.
    """

    def __init__(self, hass: HomeAssistant, env: Any, runtime_names: set[str]) -> None:
        self.hass = hass
        self.env = env
        self.known = frozenset(runtime_names)
        self.runtime_names = runtime_names
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.templates = 0
        self.spent = 0.0
        self.rendered_any = False
        self.stubbed = False
        self.stopped = False

    async def value(self, value: Any, path: str, field: str = "") -> Any:
        if isinstance(value, str):
            return await self._string(value, path, field)
        if isinstance(value, dict):
            return {
                key: await self.value(item, f"{path}.{key}", key) for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                await self.value(item, f"{path}[{index}]", field)
                for index, item in enumerate(value)
            ]
        return value

    def _real_error(self, message: str) -> bool:
        """Whether a template error is the template's own, not caused by a stand-in value."""
        if message.startswith("TemplateSyntaxError"):
            return True
        return "UndefinedError" in message and not any(
            f"'{name}'" in message for name in self.runtime_names
        )

    def _stop(self, message: str) -> None:
        if not self.stopped:
            self.stopped = True
            self.errors.append(message)

    async def _string(self, text: str, path: str, field: str) -> Any:
        if self.stopped or not template_syntax(text):
            return text
        self.templates += 1
        if self.templates > MAX_TEMPLATES:
            self._stop(f"More than {MAX_TEMPLATES} templates; the rest are not checked")
            return text
        if self.spent >= RENDER_BUDGET_S:
            self._stop(
                f"Rendering the templates took over {RENDER_BUDGET_S:g} s; the rest are not "
                "checked. Use fewer or simpler templates."
            )
            return text
        unknown, reasons = await self.hass.async_add_executor_job(
            _unsupported, self.env, text, self.known
        )
        if unknown:
            self.errors.extend(f"{path}: unknown name `{name}`" for name in unknown)
            return text
        if reasons:
            # Never compiled or rendered here: see _unsupported.
            self.stubbed = True
            self.warnings.append(
                f"{path}: not previewed: uses {', '.join(reasons)}, which draft_automation "
                "does not evaluate; it is kept as written, so a person should review it"
            )
            return ""
        touched: list[int] = []
        variables = {name: _Stub(touched) for name in self.runtime_names}
        template = Template(text, self.hass)
        started = time.monotonic()
        try:
            if await template.async_render_will_timeout(TEMPLATE_TIMEOUT_S, variables, strict=True):
                self.errors.append(f"{path}: the template takes over {TEMPLATE_TIMEOUT_S:g} s")
                return text
            info = template.async_render_to_info(variables, strict=True)
            rendered = info.result()
        except TemplateError as err:
            if touched and not self._real_error(str(err)):
                # A converter or filter got a stand-in for a value that only exists when
                # the automation runs: cannot be judged here.
                self.stubbed = True
                self.warnings.append(
                    f"{path}: not previewed, the template needs values that only exist when the "
                    "automation runs"
                )
                return ""
            self.errors.append(f"{path}: template error: {err}")
            return text
        finally:
            self.spent += time.monotonic() - started
        rendered = _unstub(rendered)
        if touched:
            self.stubbed = True
            self.warnings.append(
                f"{path}: depends on values that only exist when the automation runs "
                "(trigger, this, variables or an action's response); it is empty in this check "
                "and preview"
            )
        self.rendered_any = True
        if isinstance(rendered, list | dict) and field not in _DATA_FIELDS:
            self.errors.append(
                f"{path}: the template renders a list or object; only data fields "
                f"({', '.join(sorted(_DATA_FIELDS))}) may"
            )
        for entity_id in sorted(info.entities):
            state = self.hass.states.get(entity_id)
            if state is None:
                self.warnings.append(f"{path}: entity {entity_id} does not exist")
            elif state.state in _UNKNOWN_STATES:
                self.warnings.append(f"{path}: {entity_id} is {state.state} right now")
        return rendered


def _missing_entities(hass: HomeAssistant, value: Any, path: str) -> list[str]:
    """Warnings for entity ids in triggers or conditions that Home Assistant does not know."""
    found: list[str] = []
    registry = er.async_get(hass)
    if isinstance(value, list):
        for index, item in enumerate(value):
            found += _missing_entities(hass, item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}"
            if key == "entity_id":
                for entity_id in (
                    [item] if isinstance(item, str) else (item if isinstance(item, list) else [])
                ):
                    if (
                        isinstance(entity_id, str)
                        and _ENTITY_ID.match(entity_id)
                        and hass.states.get(entity_id) is None
                        and registry.async_get(entity_id) is None
                    ):
                        found.append(f"{here}: entity {entity_id} does not exist")
            else:
                found += _missing_entities(hass, item, here)
    return found


def _scalar_entity_ids(value: Any, path: str) -> list[str]:
    """Errors for state triggers or conditions whose entity_id is a number or boolean."""
    if isinstance(value, list):
        return [
            p
            for index, item in enumerate(value)
            for p in _scalar_entity_ids(item, f"{path}[{index}]")
        ]
    if isinstance(value, dict):
        paths: list[str] = []
        kind = value.get("trigger", value.get("platform", value.get("condition")))
        if kind in ("state", "numeric_state") and isinstance(
            value.get("entity_id"), (int, float, bool)
        ):
            paths.append(f"{path}.entity_id: invalid entity ID value")
        if "conditions" in value:
            paths.extend(_scalar_entity_ids(value["conditions"], f"{path}.conditions"))
        if "triggers" in value:
            paths.extend(_scalar_entity_ids(value["triggers"], f"{path}.triggers"))
        return paths
    return []


def _build_draft(
    raw_payload: list[dict[str, Any]],
    rendered: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    *,
    background: str,
    device_id: str,
    rotate: int,
    alias: str,
    description: str,
    triggers: list[dict[str, Any]],
    conditions: list[dict[str, Any]],
    variables: dict[str, Any],
    mode: str,
) -> dict[str, Any]:
    """The automation dict, as YAML, and the rendered payload's JSON length (blocking)."""
    # The designer's own export: the same action, with the templates kept as written
    # (`live`) and the steps that fill the variables the templates read.
    exported = export_yaml(rendered, background, device_id, live=plain(raw_payload), rotate=rotate)
    exported["setup_actions"] = steps
    automation = automation_draft(
        exported,
        alias,
        {
            "description": description,
            "triggers": plain(triggers),
            "conditions": plain(conditions),
            "mode": "queued",
            "max": 2,
            "max_exceeded": "silent",
        },
    )
    automation["actions"][-1]["action"] = _ACTIONS[mode]
    if variables:
        automation["variables"] = plain(variables)
    return {
        "automation": automation,
        "yaml": dump_yaml(automation),
        "rendered_chars": len(json.dumps(rendered, ensure_ascii=False)),
    }


async def _validate_automation(hass: HomeAssistant, automation: dict[str, Any]) -> str | None:
    """Home Assistant's own validation of the automation; the problem, or None."""
    from homeassistant.components.automation.config import async_validate_config_item

    try:
        await async_validate_config_item(hass, "", automation)
    except Exception as err:  # vol.Invalid, HomeAssistantError, ...
        return str(err)
    return None


def _preview_entity_id(hass: HomeAssistant, entry: BleEslConfigEntry) -> str | None:
    registry = er.async_get(hass)
    for entity in er.async_entries_for_device(registry, entry.runtime_data.device_id):
        if entity.domain == "image" and entity.translation_key == "preview_content":
            return entity.entity_id
    return None


class DraftAutomationTool(llm.Tool):
    """Build and check a Home Assistant automation that draws on a tag."""

    name = "draft_automation"
    integration = DOMAIN
    # Not annotated read-only: `preview` runs a dry run, which updates the tag's
    # preview image (as write_tag's dry_run does). Without `preview` it changes nothing.
    description = (
        "Draft a Home Assistant automation that writes a tag's display, and check it against this "
        "Home Assistant. It is never saved: a person reads it and creates it (Settings > "
        "Automations > Create > Edit in YAML) and can try it with Run actions. `payload` is as "
        "in write_tag (see get_payload_guide) but any plain value (text, numbers, colors) may be "
        "a Jinja template, for example \"{{ states('sensor.temp') }} C\". Templates are not "
        "allowed in `type`, `elements`, `url`, any value of a dlimg, or in keys. Only simple "
        "templates are previewed (states, attributes, basic filters; no regex, `*`, `**`, `%`): "
        "others are kept as written but not checked, with a warning. Templates are "
        "rendered with the current states and the result is checked like write_tag does; "
        "values that only exist when the automation runs (trigger, this, `variables`, action "
        "responses) are not previewed. The YAML keeps the templates, so the tag stays up to "
        "date. `triggers` and `conditions` are Home Assistant triggers and conditions (current "
        'syntax, e.g. {"trigger": "state", "entity_id": "sensor.temp"}); without triggers the '
        "automation never runs by itself. `mode` write (ble_esl.write, default) or guarded "
        "(ble_esl.write_guarded). `preview` also dry-runs the rendered payload, so the tag's "
        "preview image shows it (nothing is sent to the tag). The answer has `status` ok "
        "or invalid, `automation_yaml`, `errors` and `warnings` (with the path of each "
        "problem): fix the errors and call again."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "tag", description="Address, label id, device name or device_id from list_tags"
            ): cv.string,
            vol.Required(
                "payload",
                description="Drawing elements (see get_payload_guide); plain values may be "
                "templates",
            ): [dict],
            vol.Optional("triggers", description="Automation triggers, a list of objects"): [dict],
            vol.Optional("conditions", description="Automation conditions, a list of objects"): [
                dict
            ],
            vol.Optional(
                "variables",
                description="The automation's `variables:` (name -> value); templates may use "
                "them, but they are not previewed",
            ): dict,
            vol.Optional("alias", description="Name of the automation"): cv.string,
            vol.Optional("description", description="Description of the automation"): cv.string,
            vol.Optional(
                "mode", default="write", description="write or guarded: which action it calls"
            ): vol.In(["write", "guarded"]),
            vol.Optional(
                "rotate",
                default=0,
                description="Degrees 0/90/180/270; 90 and 270 swap the canvas width and height",
            ): vol.All(vol.Coerce(int), vol.In([0, 90, 180, 270])),
            vol.Optional("background", default="white"): vol.In(list(BACKGROUNDS)),
            vol.Optional(
                "preview",
                default=False,
                description="Also dry-run the rendered payload into the tag's preview image",
            ): cv.boolean,
        }
    )

    @_returns_tool_result
    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        # Unusable input (not an admin, unknown tag, bad arguments, empty payload) raises;
        # everything about the payload and the automation is answered as errors and warnings.
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        entry = resolve_tag(hass, args["tag"])
        data = entry.runtime_data
        if not data.device_id:
            raise HomeAssistantError("This tag has no registered device")
        raw_payload: list[dict[str, Any]] = args["payload"]
        if not raw_payload:
            raise HomeAssistantError("payload is empty; add at least one element.")
        options = {**entry.data, **entry.options}
        preset = resolve_preset(
            hass, data.protocol, data.address, options.get(CONF_MODEL, DEFAULT_MODEL)
        ).preset
        canvas = oriented_preset(preset, args["rotate"])
        palette = _palette_names(preset)
        triggers = args.get("triggers", [])
        conditions = args.get("conditions", [])
        variables = args.get("variables", {})
        warnings: list[str] = []

        # What the raw payload may not contain is decided before anything is rendered.
        env = Template("", hass)._env
        errors = await hass.async_add_executor_job(_template_policy, raw_payload)
        refused = bool(errors)
        # Scans the whole payload (a data: URL can be megabytes): not on the event loop.
        steps = await hass.async_add_executor_job(forecast_steps, raw_payload)
        runtime = {*_RUNTIME_NAMES, *variables, *(step["response_variable"] for step in steps)}
        renderer = _Renderer(hass, env, runtime)
        rendered = raw_payload if errors else plain(await renderer.value(raw_payload, "payload"))
        errors += renderer.errors
        warnings += renderer.warnings

        if not errors:
            try:
                await hass.async_add_executor_job(
                    validate_untrusted_payload,
                    rendered,
                    True,
                    (canvas.width, canvas.height),
                    POLICY,
                )
            except ValueError as err:
                errors.append(str(err))
            issue_errors, issue_warnings = await hass.async_add_executor_job(
                _payload_issues, rendered
            )
            errors += issue_errors
            warnings += issue_warnings
            if errors and renderer.stubbed:
                errors.append(
                    "Values that only exist when the automation runs were replaced by empty "
                    "strings for this check; an error on such a value may not be real."
                )
            if not errors:
                warnings += await hass.async_add_executor_job(
                    _payload_image_warnings, rendered, palette, args["background"]
                )

        warnings += _missing_entities(hass, triggers, "triggers")
        warnings += _missing_entities(hass, conditions, "conditions")
        built = await hass.async_add_executor_job(
            partial(
                _build_draft,
                raw_payload,
                rendered,
                steps,
                background=args["background"],
                device_id=data.device_id,
                rotate=args["rotate"],
                alias=args.get("alias") or f"BLE ESL: {_device_name(hass, entry)}",
                description=args.get("description", ""),
                triggers=triggers,
                conditions=conditions,
                variables=variables,
                mode=args["mode"],
            )
        )
        automation = built["automation"]
        if not triggers:
            warnings.append(
                "No triggers: the automation never runs by itself. Pass `triggers`, or a person "
                "has to add them in Home Assistant."
            )
        safe, validation_errors, validation_warnings = await hass.async_add_executor_job(
            _validation_copy, env, automation, refused
        )
        errors += validation_errors
        warnings += validation_warnings
        if problem := await _validate_automation(hass, safe):
            errors.append(f"Home Assistant rejects the automation: {problem}")
            errors += _scalar_entity_ids(triggers, "triggers")
            errors += _scalar_entity_ids(conditions, "conditions")

        result: dict[str, Any] = {
            "status": "invalid" if errors else "ok",
            "tag": data.address,
            **_canvas(canvas),
            "automation_yaml": built["yaml"],
            "automation": automation,
        }
        if renderer.rendered_any and not errors:
            if built["rendered_chars"] <= MAX_RENDERED_PREVIEW_CHARS:
                result["rendered_payload"] = rendered
            else:
                warnings.append("rendered_payload is left out because it is long")

        if args["preview"]:
            if errors:
                warnings.append("preview skipped: fix the errors first")
            else:
                warnings += await self._preview(hass, entry, rendered, args, result)

        result["errors"] = errors[:20]
        if len(errors) > 20:
            result["errors"].append(f"{len(errors) - 20} more errors omitted")
        if warnings:
            result["warnings"] = warnings[:20]
            if len(warnings) > 20:
                result["warnings"].append(f"{len(warnings) - 20} more warnings omitted")
        result["note"] = (
            "Nothing was saved. The saved automation runs in trusted mode, so a person should "
            "read automation_yaml, then create it in Home Assistant (Settings > Automations & "
            "scenes > Create automation > Edit in YAML) and can test it with Run actions."
        )
        return result

    async def _preview(
        self,
        hass: HomeAssistant,
        entry: BleEslConfigEntry,
        rendered: list[dict[str, Any]],
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> list[str]:
        """Dry-run the rendered payload (nothing is sent); returns warnings."""
        try:
            _take_dry_run_slot(hass, entry)
        except HomeAssistantError as err:
            return [f"preview skipped: {err}"]
        write_data = {
            "payload": rendered,
            "rotate": args["rotate"],
            "background": args["background"],
            "dry_run": True,
        }
        try:
            await async_write_entry(hass, entry, write_data, untrusted=True)
        except WriteFailed as err:
            return [f"preview failed: {err.outcome.error}"]
        except HomeAssistantError as err:
            return [f"preview failed: {err}"]
        except Exception as err:
            _LOGGER.exception("Preview of a drafted automation failed unexpectedly")
            return [f"preview failed: {type(err).__name__}: {err}"]
        result["preview"] = {
            "updated": True,
            "image_entity": _preview_entity_id(hass, entry),
            "note": "Rendered only; nothing was sent to the tag.",
        }
        return []
