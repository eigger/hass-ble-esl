"""Structural limits for payloads an LLM wrote."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
import re

from PIL import Image
import pytest
import yaml

from custom_components.ble_esl.designer.design_templates import build, load_templates
from custom_components.ble_esl.payload_limits import (
    ALLOWED_TYPES,
    validate_untrusted_payload,
)

CANVAS = (296, 128)
ROOT = Path(__file__).resolve().parents[3]


def data_url(size=(8, 8)) -> str:
    buffer = BytesIO()
    Image.new("RGB", size, "red").save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def check(payload, canvas=CANVAS) -> None:
    validate_untrusted_payload(payload, True, canvas)


def text(**extra):
    return {"type": "text", "x": 0, "y": 0, "value": "hi", **extra}


def dlimg(**extra):
    return {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": data_url(), **extra}


REFUSED = [
    # repros from the review
    [text(value="W" * 5000, size=4000, rotation=1)],
    [
        {
            "type": "new_multiline",
            "x": 0,
            "y": 0,
            "value": "W" * 100000,
            "size": 4000,
            "fit": "height",
            "width": 100,
            "height": 50,
        }
    ],
    [{"type": "star_rating", "x": 0, "y": 0, "rating": 3, "max": 1e9}],
    [{"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": [1e-6, 1e-6]}],
    [{"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": "0.000001,0.000001"}],
    [{"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": ["0.5"]}],
    [{"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": [3] * 60}],
    [
        {
            "type": "rectangle_pattern",
            "x_start": 0,
            "y_start": 0,
            "x_size": 1,
            "y_size": 1,
            "x_repeat": 4096,
            "y_repeat": 4096,
            "x_offset": 2,
            "y_offset": 2,
        }
    ],
    [{"type": "plot", "data": [{"entity": "sensor.a"}], "yaxis": {"grid": 1, "tick_every": 1e-9}}],
    [{"type": "plot", "data": [{"entity": "sensor.a"}], "yaxis": {"grid": "1"}}],
    [{"type": "plot", "data": [{"entity": "sensor.a"}], "yaxis": {"tick_every": "0.0001"}}],
    # element types that are not reviewed
    [{"type": "shell", "x": 0, "y": 0}],
    [{"type": "TEXT", "x": 0, "y": 0, "value": "a"}],
    [{"x": 0, "y": 0}],
    ["text"],
    # numbers read as strings, and relative to the canvas
    [dlimg(xsize="100000", ysize="100000")],
    [dlimg(xsize=" 700 ")],
    [text(size="99999")],
    [text(size=600)],
    [text(x=5000)],
    [text(y=-300)],
    [{"type": "rectangle", "x_start": 0, "y_start": 0, "x_end": "1e9", "y_end": 5}],
    [{"type": "rectangle", "x_start": 0, "y_start": 0, "x_end": "nan", "y_end": 1}],
    [{"type": "circle", "x": 10, "y": 10, "radius": 5000}],
    [{"type": "gauge", "x": 50, "y": 50, "radius": 30, "progress": 5, "size": 5000}],
    [
        {
            "type": "text_fit",
            "x": 0,
            "y": 0,
            "width": 50,
            "height": 20,
            "value": "a",
            "size": 400,
            "min_size": 10,
            "max_lines": 100000,
        }
    ],
    # surfaces, history, counts
    [{"type": "qrcode", "x": 0, "y": 0, "data": "a", "boxsize": 100}],
    [{"type": "qrcode", "x": 0, "y": 0, "data": "a", "border": 100000}],
    [{"type": "qrcode", "x": 0, "y": 0, "data": "a" * 1500, "boxsize": 8}],
    [{"type": "datamatrix", "x": 0, "y": 0, "data": "a", "boxsize": 100}],
    [{"type": "barcode", "x": 0, "y": 0, "data": "1234", "dpi": 100000}],
    [{"type": "barcode", "x": 0, "y": 0, "data": "1234", "module_width": 50}],
    [{"type": "plot", "data": [{"entity": "sensor.a"}], "duration": 10**9}],
    [{"type": "plot", "data": [{"entity": f"sensor.e{i}"} for i in range(9)]}],
    [{"type": "plot", "data": [{"entity": f"sensor.e{i}"} for i in range(5)]}],
    [{"type": "plot", "data": [{"entity": "sensor.a"}], "duration": 86401}],
    [
        {"type": "plot", "data": [{"entity": "sensor.a"}], "duration": "7d"}
        | {"duration": 7 * 86400}
    ],
    [dlimg(xsize=297, ysize=128)],
    [dlimg(xsize=100, ysize="297")],
    [text()] * 201,
    [{"type": "group", "elements": [text()] * 201}],
    [{"type": "table", "x": 0, "y": 0, "columns": [10], "rows": [["x"] * 50] * 200}],
    [text(value="x" * 2001)],
    [text(value="x" * 1500)] * 14,
    [{"type": "table", "x": 0, "y": 0, "columns": [10], "rows": [["x" * 3000]]}],
    [text(value="x" * 400, size=100, max_width=300)],
    [text(value="x" * 60, size=60)],
    # round 3
    [text(value=("W" * 20 + "\n") * 95, size=20, spacing=592, rotation=45)],
    [text(value=("W" * 20 + "\n") * 95, size=20, spacing=40, rotation=45)],
    [{"type": "stack", "x": 0, "y": 0, "class": "gap-[10000000]", "elements": [text()]}],
    [{"type": "stack", "x": 0, "y": 0, "class": "p-[10000000]", "elements": [text()]}],
    [
        {
            "type": "stack",
            "x": 0,
            "y": 0,
            "elements": [text(**{"class": "-my-[10000000]"})],
        }
    ],
    [{"type": "stack", "x": 0, "y": 0, "elements": [text(layout={"basis": "10000000"})]}],
    [{"type": "stack", "x": 0, "y": 0, "elements": [text(layout={"basis": "1000000%"})]}],
    [{"type": "stack", "x": 0, "y": 0, "elements": [text(layout={"basis": "abc"})]}],
    [{"type": "stack", "x": 0, "y": 0, "elements": [text(layout={"margin": "100000"})]}],
    [{"type": "stack", "x": 0, "y": 0, "gap": "100000", "elements": [text(), text()]}],
    [{"type": "stack", "x": 0, "y": 0, "padding": 100000, "elements": [text()]}],
    [{"type": "column", "x": 0, "y": 0, "gap": 290, "elements": [text()] * 20}],
    [{"type": "row", "x": 0, "y": 0, "elements": [dlimg(xsize=500)] * 4}],
    [
        {
            "type": "text_fit",
            "x": 0,
            "y": 0,
            "width": 3200,
            "height": 1,
            "value": "a " * 1000,
            "size": 248,
            "min_size": 1,
        }
    ],
    # nested containers: area
    [
        {
            "type": "group",
            "x": 0,
            "y": 0,
            "width": 296,
            "height": 128,
            "elements": [
                {
                    "type": "group",
                    "width": 296,
                    "height": 128,
                    "elements": [
                        {
                            "type": "group",
                            "width": 296,
                            "height": 128,
                            "elements": [
                                {
                                    "type": "stack",
                                    "width": 296,
                                    "height": 128,
                                    "elements": [
                                        {"type": "row", "width": 296, "height": 128, "elements": []}
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    ]
    + [{"type": "column", "width": 592, "height": 256, "elements": []}] * 2,
    [{"type": "group", "width": 592, "height": 256, "elements": []}] * 3,
    [{"type": "group", "x": 0, "y": 0, "width": "100000", "height": 10, "elements": []}],
]


@pytest.mark.parametrize("payload", REFUSED)
def test_structural_limits_refuse(payload) -> None:
    with pytest.raises(ValueError):
        check(payload)


def test_text_fit_work_is_bounded_on_a_large_canvas() -> None:
    element = {
        "type": "text_fit",
        "x": 0,
        "y": 0,
        "width": 3200,
        "height": 1,
        "value": "a " * 1000,
        "size": 248,
        "min_size": 1,
    }
    with pytest.raises(ValueError, match="too many sizes"):
        check([element], (1600, 1200))
    check([{**element, "value": "a " * 20, "size": 60, "min_size": 8}], (1600, 1200))


def test_limits_follow_the_canvas() -> None:
    wide = [text(x=1500, size=300)]
    with pytest.raises(ValueError):
        check(wide, (296, 128))
    check(wide, (1600, 1200))
    with pytest.raises(ValueError, match="canvas"):
        check([{"type": "circle", "x": 10, "y": 10, "radius": 700}], (296, 128))
    check([{"type": "circle", "x": 10, "y": 10, "radius": 700}], (800, 480))


def test_ordinary_payloads_pass() -> None:
    check(
        [
            {
                "type": "rectangle",
                "x_start": 0,
                "y_start": 0,
                "x_end": 295,
                "y_end": 40,
                "fill": "black",
            },
            text(value="Milk 1.99", size="22", color="white"),
            {"type": "qrcode", "x": 0, "y": 0, "data": "https://example.com/x", "boxsize": 3},
            {"type": "barcode", "x": 0, "y": 0, "data": "123456789012"},
            {
                "type": "plot",
                "data": [{"entity": "sensor.a"}, {"entity": "sensor.b"}],
                "yaxis": {"grid": 5, "tick_every": 1},
            },
            {"type": "plot", "data": [{"entity": "sensor.a"}], "duration": "3600"},
            {
                "type": "plot",
                "data": [{"entity": f"sensor.{c}"} for c in "abcd"],
                "duration": 86400,
            },
            dlimg(xsize=296, ysize=296),
            {"type": "gauge", "x": 50, "y": 50, "radius": 30, "progress": 250000, "max_value": 1e6},
            text(value=1234567, size="22"),
            {
                "type": "sparkline",
                "x": 0,
                "y": 0,
                "width": 50,
                "height": 20,
                "values": [100000, 200000],
                "max": 500000,
            },
            {"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": [4, 2]},
            {"type": "line", "x_start": 0, "x_end": 100, "y_start": 5, "dash": "4,2"},
            {"type": "star_rating", "x": 0, "y": 0, "rating": 3.5, "max": 5},
            {
                "type": "rectangle_pattern",
                "x_start": 0,
                "y_start": 0,
                "x_size": 5,
                "y_size": 5,
                "x_repeat": 20,
                "y_repeat": 10,
                "x_offset": 8,
                "y_offset": 8,
            },
            {"type": "table", "x": 0, "y": 0, "columns": [60, 60], "rows": [["5000", "a"]]},
            {
                "type": "group",
                "x": 0,
                "y": 0,
                "width": 296,
                "height": 128,
                "elements": [{"type": "stack", "width": 100, "height": 50, "elements": [text()]}],
            },
            {
                "type": "text_fit",
                "x": 0,
                "y": 0,
                "width": 100,
                "height": 40,
                "value": "x" * 120,
                "size": 24,
                "min_size": 8,
                "max_lines": 3,
            },
            dlimg(xsize="296", ysize="128"),
            {
                "type": "stack",
                "x": 0,
                "y": 0,
                "gap": 4,
                "padding": 6,
                "elements": [
                    text(layout={"grow": 1, "basis": "50%", "margin": 4}),
                    text(layout={"basis": 60}),
                ],
            },
            text(value="Line one\nLine two", size=20, spacing=6, rotation=45),
        ]
    )


def test_allowed_types_all_exist_in_imagespec() -> None:
    from imagespec.registry import known_types

    assert set(known_types()) >= ALLOWED_TYPES


def _walk_payload_blocks():
    """YAML payloads in the docs and examples, as the user would paste them."""
    files = [*ROOT.glob("docs/**/*.md"), ROOT / "README.md", ROOT / "README.ko.md"]
    for path in files:
        for block in re.findall(r"```ya?ml\n(.*?)```", path.read_text(encoding="utf-8"), re.S):
            yield path.name, block
    for path in (ROOT / "examples").glob("**/*.yaml"):
        yield path.name, path.read_text(encoding="utf-8")


def _without_jinja(node):
    """Jinja is only evaluated by Home Assistant in an administrator's action; an agent's
    strings are literal text, so stand each template in with the short text it renders to."""
    if isinstance(node, str):
        return "x" if "{%" in node or "{{" in node else node
    if isinstance(node, dict):
        return {key: _without_jinja(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_without_jinja(item) for item in node]
    return node


def _payloads_in(node):
    """Every list of elements (a `payload:` value) found in a parsed document."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "payload" and isinstance(value, list):
                yield value
            else:
                yield from _payloads_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _payloads_in(item)
        if node and all(isinstance(i, dict) and "type" in i for i in node):
            yield node


def test_documented_payloads_are_not_refused() -> None:
    checked = 0
    for name, block in _walk_payload_blocks():
        try:
            document = yaml.safe_load(block)
        except yaml.YAMLError:
            continue
        for payload in _payloads_in(document):
            if not all(isinstance(i, dict) for i in payload):
                continue  # a "..." placeholder in an illustration
            if any(
                i.get("type") == "dlimg"
                and not str(i.get("url", "")).startswith(("https://", "data:"))
                for i in payload
                if isinstance(i, dict)
            ):
                continue  # the local-file examples are meant for administrators
            if not all(isinstance(i, dict) and i.get("type") in ALLOWED_TYPES for i in payload):
                pytest.fail(f"{name}: a documented element type is not allowed: {payload}")
            validate_untrusted_payload(_without_jinja(payload), False, (1600, 1200))
            checked += 1
    assert checked >= 5


@pytest.mark.parametrize(
    "size", [(250, 128), (296, 128), (400, 300), (800, 480), (1600, 1200), (1200, 1600)]
)
def test_designer_template_payloads_are_not_refused(size) -> None:
    templates = load_templates()
    assert templates
    for template in templates.values():
        for colors in ("BW", "BWRY"):
            built = build(template, size[0], size[1], colors)
            validate_untrusted_payload(_without_jinja(built["payload"]), False, size)
