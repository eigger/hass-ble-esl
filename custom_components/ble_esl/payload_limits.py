"""Structural limits for payloads a language model wrote.

A single element can ask for far more memory or time than its payload size
suggests (a huge font, a billion-star rating, a dash of 0.000001 px). Rather
than chase individual numbers, an untrusted payload may use only element types
listed here, every number is bounded relative to the tag's canvas, text is
capped, and the few options that are loop counts get their own limits. Numbers
are read as imagespec reads them, so numeric strings count.
"""

from __future__ import annotations

import math
from typing import Any

from imagespec.registry import get_spec
from imagespec.spec import walk_fields
from imagespec.utils import to_number

from .safe_images import validate_dlimg_url

# Element types that were reviewed and can be bounded. Anything else is refused.
ALLOWED_TYPES = frozenset(
    {
        "text",
        "text_fit",
        "text_box",
        "multiline",
        "new_multiline",
        "rich_text",
        "table",
        "icon",
        "line",
        "rectangle",
        "rectangle_pattern",
        "circle",
        "ellipse",
        "arc",
        "polygon",
        "gauge",
        "progress_bar",
        "sparkline",
        "pie",
        "diagram",
        "qrcode",
        "barcode",
        "datamatrix",
        "battery",
        "star_rating",
        "legend",
        "plot",
        "dlimg",
        "group",
        "stack",
        "row",
        "column",
    }
)
CONTAINERS = frozenset({"group", "stack", "row", "column"})

MAX_ELEMENTS = 200
MAX_NODES = 5000
MAX_DEPTH = 8
MAX_STRING = 2000
MAX_TEXT_TOTAL = 20000
MAX_FONT = 2048
MAX_PLOT_SECONDS = 7 * 86400
MAX_PLOT_ENTITIES = 8
MAX_DPI = 600
MAX_STARS = 50
MAX_PATTERN_CELLS = 10000
MAX_DASH_ITEMS = 50
MAX_LINES = 200
CONTAINER_AREA_FACTOR = 8
TEXT_AREA_FACTOR = 32
DEFAULT_CANVAS = (1000, 1000)

_COORDS = frozenset(
    {
        "x",
        "y",
        "x_start",
        "y_start",
        "x_end",
        "y_end",
        "offset_y",
        "start_y",
        "x_offset",
        "y_offset",
        "y_padding",
    }
)
_FONTS = frozenset({"size", "min_size", "font_size", "legend_size", "swatch_size"})
_ANGLES = frozenset({"start_angle", "end_angle", "rotate", "rotation"})
# Numbers that are data, not sizes.
_DATA = frozenset(
    {
        "min",
        "max",
        "low",
        "high",
        "progress",
        "level",
        "rating",
        "min_value",
        "max_value",
        "low_threshold",
        "value",
        "values",
        "data",
    }
)
# Text-bearing elements: (key holding the text, wraps its text itself).
_TEXT = {
    "text": ("value", False),
    "text_box": ("value", False),
    "multiline": ("value", False),
    "new_multiline": ("value", True),
    "text_fit": ("value", True),
}


def _number(value: Any) -> float | None:
    """A value as imagespec reads it (numeric strings count), or None if it is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = to_number(value)
        except ValueError:
            # imagespec 1.2 refuses nan/inf here; 1.1 may not. Read them, so they are refused here.
            try:
                value = float(value.strip())
            except ValueError:
                return None
    if isinstance(value, int | float):
        return float(value)
    return None


class _Check:
    """The limits for one payload, and what it has used so far."""

    def __init__(self, canvas: tuple[int, int], decode: bool) -> None:
        self.width, self.height = canvas
        self.side = max(canvas)
        self.decode = decode
        self.font_cap = min(MAX_FONT, 2 * self.side)
        self.nodes = 0
        self.elements = 0
        self.text_total = 0
        self.container_area = 0.0
        self.plot_entities: set[str] = set()
        self.numeric: frozenset[str] = frozenset()
        """Names the current element declares as numbers: only those strings count as numbers."""

    # ── numbers ──────────────────────────────────────────────────────────

    def number(self, key: str, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError(f"{key} must be a finite number")
        if key in _DATA:
            return
        if key in _COORDS:
            low, high = -self.side, 2 * self.side
            if not low <= value <= high:
                raise ValueError(
                    f"{key}={value:g} is far outside the {self.width}x{self.height} canvas"
                )
        elif key in _FONTS:
            if not 0 <= value <= self.font_cap:
                raise ValueError(f"{key}={value:g} is over the {self.font_cap} px font size limit")
        elif key in _ANGLES:
            if abs(value) > 3600:
                raise ValueError(f"{key}={value:g} is not a sensible angle")
        elif key == "duration":
            if abs(value) > MAX_PLOT_SECONDS:
                raise ValueError(f"duration={value:g} is over the {MAX_PLOT_SECONDS} second limit")
        elif key == "dpi":
            if not 0 < value <= MAX_DPI:
                raise ValueError(f"dpi must be between 1 and {MAX_DPI}")
        elif key == "max_lines":
            if not 0 <= value <= MAX_LINES:
                raise ValueError(f"max_lines is over {MAX_LINES}")
        elif key == "grid":
            if value < 2:
                raise ValueError("grid must be at least 2")
        elif key == "tick_every":
            if value < 0.01:
                raise ValueError("tick_every must be at least 0.01")
        elif abs(value) > 2 * self.side:
            raise ValueError(f"{key}={value:g} is over twice the {self.width}x{self.height} canvas")

    def text(self, key: str, value: str) -> None:
        if key == "url":
            return
        if len(value) > MAX_STRING:
            raise ValueError(f"a text of {len(value)} characters is over the {MAX_STRING} limit")
        self.text_total += len(value)
        if self.text_total > MAX_TEXT_TOTAL:
            raise ValueError(f"the payload has more than {MAX_TEXT_TOTAL} characters of text")
        if key == "dash":
            self.dash([part for part in value.split(",") if part.strip()])

    def dash(self, parts: list[Any]) -> None:
        if len(parts) > MAX_DASH_ITEMS:
            raise ValueError(f"dash has more than {MAX_DASH_ITEMS} items")
        for part in parts:
            number = _number(part)
            if number is None or not 1 <= number <= 2 * self.side:
                raise ValueError(
                    "every dash length must be a number from 1 to twice the canvas size"
                )

    # ── generic values ───────────────────────────────────────────────────

    def scan(self, value: Any, key: str, depth: int) -> None:
        """Bound a value of any kind that is not itself an element."""
        if depth > MAX_DEPTH:
            raise ValueError("payload is nested too deeply")
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise ValueError(f"payload has more than {MAX_NODES} values")
        if isinstance(value, str):
            self.text(key, value)
            number = _number(value) if key in self.numeric else None
            if number is not None:
                self.number(key, number)
        elif isinstance(value, bool):
            return
        elif isinstance(value, int | float):
            self.number(key, float(value))
        elif isinstance(value, list):
            if key == "dash":
                self.dash(value)
            for item in value:
                self.scan(item, key, depth + 1)
        elif isinstance(value, dict):
            for sub_key, item in value.items():
                self.scan(item, str(sub_key), depth + 1)

    # ── elements ─────────────────────────────────────────────────────────

    def elements_of(self, items: Any, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise ValueError("payload is nested too deeply")
        if not isinstance(items, list):
            raise ValueError("elements must be a list")
        for item in items:
            self.element(item, depth)

    def element(self, node: Any, depth: int) -> None:
        if not isinstance(node, dict):
            raise ValueError("every element must be an object")
        self.nodes += 1
        self.elements += 1
        if self.elements > MAX_ELEMENTS:
            raise ValueError(f"payload has more than {MAX_ELEMENTS} elements")
        kind = node.get("type")
        if not isinstance(kind, str) or kind not in ALLOWED_TYPES:
            raise ValueError(
                f"element type {kind!r} is not allowed; use one of: "
                + ", ".join(sorted(ALLOWED_TYPES))
            )
        if kind == "dlimg":
            validate_dlimg_url(node.get("url"), decode=self.decode)
        spec = get_spec(kind)
        self.numeric = frozenset(
            field.name
            for _path, field in walk_fields(spec.fields)
            if field.kind in ("number", "integer")
            or (field.kind == "array" and field.items == "number")
        )
        for key, value in node.items():
            if key == "elements" and kind in CONTAINERS:
                continue
            self.scan(value, str(key), depth + 1)
        if kind in CONTAINERS:
            self.container(node)
            self.elements_of(node.get("elements", []), depth + 1)
        self.specific(kind, node, spec)

    def get(self, node: dict, spec: Any, name: str) -> float:
        """A number of an element, or the spec's default."""
        number = _number(node.get(name))
        if number is not None:
            return number
        field = spec.field(name) if spec is not None else None
        default = _number(field.default) if field is not None else None
        return default if default is not None else 0.0

    def container(self, node: dict) -> None:
        width = _number(node.get("width"))
        height = _number(node.get("height"))
        self.container_area += (width if width is not None else self.width) * (
            height if height is not None else self.height
        )
        if self.container_area > CONTAINER_AREA_FACTOR * self.width * self.height:
            raise ValueError("the containers (group, stack, row, column) cover too much area")

    def specific(self, kind: str, node: dict, spec: Any) -> None:
        limit = 4 * self.side
        if kind == "plot":
            for series in node.get("data") or []:
                if isinstance(series, dict):
                    self.plot_entities.add(str(series.get("entity", "")))
            if len(self.plot_entities) > MAX_PLOT_ENTITIES:
                raise ValueError(f"plots may read at most {MAX_PLOT_ENTITIES} entities")
        elif kind == "star_rating":
            if self.get(node, spec, "max") > MAX_STARS:
                raise ValueError(f"star_rating max is over {MAX_STARS}")
        elif kind == "rectangle_pattern":
            if max(self.get(node, spec, "x_repeat"), 0) * max(
                self.get(node, spec, "y_repeat"), 0
            ) > (MAX_PATTERN_CELLS):
                raise ValueError(f"rectangle_pattern repeats over {MAX_PATTERN_CELLS} cells")
        elif kind == "qrcode":
            modules = min(177, math.ceil(math.sqrt(28 * len(str(node.get("data", ""))) + 400)))
            side = (modules + 2 * max(self.get(node, spec, "border"), 0)) * self.get(
                node, spec, "boxsize"
            )
            if side > limit:
                raise ValueError("the qrcode would be much larger than the canvas")
        elif kind == "datamatrix":
            modules = min(144, math.ceil(math.sqrt(16 * len(str(node.get("data", ""))) + 100)) + 2)
            if modules * self.get(node, spec, "boxsize") > limit:
                raise ValueError("the datamatrix would be much larger than the canvas")
        elif kind == "barcode":
            dpi = self.get(node, spec, "dpi") or 300
            modules = 11 * len(str(node.get("data", ""))) + 35
            width_mm = modules * self.get(node, spec, "module_width") + 2 * self.get(
                node, spec, "quiet_zone"
            )
            height_mm = (
                self.get(node, spec, "module_height")
                + self.get(node, spec, "text_distance")
                + self.get(node, spec, "font_size")
            )
            if max(width_mm, height_mm) * dpi / 25.4 > limit:
                raise ValueError("the barcode would be much larger than the canvas")
        if kind in _TEXT:
            self.text_extent(kind, node, spec)

    def text_extent(self, kind: str, node: dict, spec: Any) -> None:
        """Text that cannot fit anywhere near the canvas would only cost memory and time."""
        key, wraps = _TEXT[kind]
        value = node.get(key)
        if not isinstance(value, str | int | float) or isinstance(value, bool):
            return
        text = str(value)
        size = self.get(node, spec, "size")
        wraps = wraps or _number(node.get("max_width")) is not None
        factor = 2 * TEXT_AREA_FACTOR if wraps else TEXT_AREA_FACTOR
        if len(text) * size * size > factor * self.width * self.height:
            raise ValueError("the text is far too large for the canvas")
        if not wraps:
            longest = max((len(line) for line in text.splitlines()), default=0)
            if longest * size > 8 * self.side:
                raise ValueError("a line of text is far wider than the canvas")


def validate_untrusted_payload(
    payload: Any, decode: bool = True, canvas: tuple[int, int] | None = None
) -> None:
    """Check a payload a language model wrote (ValueError).

    Only reviewed element types, numbers bounded relative to `canvas` (the
    working canvas, width x height), capped text, limited loop counts and
    plot history, and every `dlimg` URL. With `decode` an inline image is
    decoded far enough to check its size, which takes time: call it off the
    event loop.
    """
    check = _Check(canvas or DEFAULT_CANVAS, decode)
    check.elements_of(payload, 0)
