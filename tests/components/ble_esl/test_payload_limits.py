"""The integration's own payloads against imagespec's untrusted-payload limits.

The limits themselves are tested in imagespec; this checks that what ble_esl
documents and ships (docs, examples, design templates) is not refused by them.
"""

from __future__ import annotations

from pathlib import Path
import re

from imagespec.untrusted import ALLOWED_TYPES, validate_untrusted_payload
import pytest
import yaml

from custom_components.ble_esl.designer.design_templates import build, load_templates
from custom_components.ble_esl.untrusted_render import POLICY

ROOT = Path(__file__).resolve().parents[3]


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
            validate_untrusted_payload(_without_jinja(payload), False, (1600, 1200), POLICY)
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
            validate_untrusted_payload(_without_jinja(built["payload"]), False, size, POLICY)
