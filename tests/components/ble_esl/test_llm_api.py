"""The LLM API (MCP Server tools) through a real Home Assistant."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
from io import BytesIO
import json
import time
from typing import Any
from unittest.mock import patch

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    label_registry as lr,
    llm,
)
from jinja2 import Environment
from PIL import Image
import pytest
import voluptuous as vol
import yaml

from custom_components.ble_esl import llm_api

try:  # The converter the MCP Server uses: probatio from 2026, voluptuous_openapi before.
    from probatio import to_openapi
except ImportError:
    from voluptuous_openapi import convert as to_openapi
from custom_components.ble_esl.const import CONF_PREVENT_DUPLICATE_SEND
from custom_components.ble_esl.llm_api import _GUIDE_ELEMENTS, _WRITES
from tests.components.ble_esl.conftest import ADDRESS, device_id_of, setup_entry
from tests.components.ble_esl.writes import fail, ok

ADDRESS2 = "66:66:54:20:00:77"


async def settle(hass: HomeAssistant, condition) -> None:
    """Background tasks are not awaited by async_block_till_done: poll."""
    for _ in range(100):
        await hass.async_block_till_done()
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition never became true")


def prevent_duplicates(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(entry, options={CONF_PREVENT_DUPLICATE_SEND: True})


PAYLOAD = [{"type": "text", "value": "hi", "x": 0, "y": 0}]


@pytest.fixture(autouse=True)
def no_dry_run_wait(monkeypatch):
    """Most tests run several dry runs in a row."""
    monkeypatch.setattr(llm_api, "MIN_DRY_RUN_INTERVAL_S", 0.0)


def png_data_url() -> str:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def ctx(user=None) -> llm.LLMContext:
    return llm.LLMContext(
        platform="test",
        context=Context(user_id=user.id) if user else Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def call(hass: HomeAssistant, user, tool: str, **args: Any) -> dict[str, Any]:
    return await call_with(hass, ctx(user), tool, args)


async def raw_call(hass, llm_context, tool: str, args: dict[str, Any]) -> Any:
    """The tool's answer as returned: a ToolResult or, on older Home Assistant, a dict."""
    instance = await llm.async_get_api(hass, "ble_esl", llm_context)
    for candidate in instance.tools:
        if candidate.name == tool:
            return await candidate.async_call(
                hass, llm.ToolInput(tool_name=tool, tool_args=args), llm_context
            )
    raise AssertionError(tool)


async def call_with(hass, llm_context, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await raw_call(hass, llm_context, tool, args)
    # A ToolResult where Home Assistant has one (the plain dict is deprecated).
    return result.data if hasattr(result, "data") else result


@dataclasses.dataclass
class FakeToolResult:
    data: dict[str, Any]
    error: bool = False


@pytest.mark.skipif(not hasattr(llm, "ToolResult"), reason="this Home Assistant has no ToolResult")
async def test_tools_return_the_real_tool_result(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    result = await raw_call(hass, ctx(hass_admin_user), "list_tags", {})
    assert isinstance(result, llm.ToolResult)
    assert "tags" in result.data


async def test_tools_return_tool_result_when_home_assistant_has_it(
    hass: HomeAssistant, wolink_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "_ToolResult", FakeToolResult)
    context = ctx(hass_admin_user)
    write = {"tag": ADDRESS, "payload": PAYLOAD, "dry_run": True}
    draft = {"tag": ADDRESS, "payload": PAYLOAD}
    for tool, args, status in (
        ("list_tags", {}, None),
        ("get_payload_guide", {}, None),
        ("write_tag", write, "preview"),
        ("draft_automation", draft, "ok"),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, FakeToolResult)
        assert isinstance(result.data, dict)
        if status:
            assert result.data["status"] == status


async def test_tools_return_a_plain_dict_without_tool_result(
    hass: HomeAssistant, wolink_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "_ToolResult", None)
    context = ctx(hass_admin_user)
    write = {"tag": ADDRESS, "payload": PAYLOAD, "dry_run": True}
    draft = {"tag": ADDRESS, "payload": PAYLOAD}
    for tool, args, status in (
        ("list_tags", {}, None),
        ("get_payload_guide", {}, None),
        ("write_tag", write, "preview"),
        ("draft_automation", draft, "ok"),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, dict)
        if status:
            assert result["status"] == status


async def test_api_registered_with_serializable_tools(hass: HomeAssistant, wolink_entry) -> None:
    instance = await llm.async_get_api(hass, "ble_esl", ctx())
    assert [tool.name for tool in instance.tools] == [
        "list_tags",
        "get_payload_guide",
        "write_tag",
        "draft_automation",
    ]
    schemas = {
        tool.name: to_openapi(tool.parameters, custom_serializer=instance.custom_serializer)
        for tool in instance.tools
    }
    json.dumps(schemas)
    write = schemas["write_tag"]
    assert write["properties"]["payload"]["type"] == "array"
    assert write["properties"]["payload"]["items"]["type"] == "object"
    assert write["properties"]["image"]["type"] == "string"
    assert list(write["properties"]["mode"]["enum"]) == ["write", "guarded"]
    assert write["properties"]["mode"]["default"] == "write"
    assert list(write["properties"]["rotate"]["enum"]) == [0, 90, 180, 270]
    assert write["required"] == ["tag"]
    draft = schemas["draft_automation"]
    assert draft["required"] == ["tag", "payload"]
    assert draft["properties"]["triggers"]["type"] == "array"
    assert list(draft["properties"]["mode"]["enum"]) == ["write", "guarded"]
    for schema in (write, draft):
        for field in ("mode", "rotate", "background"):
            assert isinstance(schema["properties"][field]["enum"], list)


async def test_tools_name_their_integration(
    hass: HomeAssistant, wolink_entry, caplog: pytest.LogCaptureFixture
) -> None:
    """Untagged tools log a warning and stop working in Home Assistant 2027.10 (#380)."""
    instance = await llm.async_get_api(hass, "ble_esl", ctx())
    # Home Assistant fills in a missing integration itself, so check the classes.
    assert {
        type(tool).__name__: vars(type(tool)).get("integration") for tool in instance.tools
    } == {
        "ListTagsTool": "ble_esl",
        "PayloadGuideTool": "ble_esl",
        "WriteTagTool": "ble_esl",
        "DraftAutomationTool": "ble_esl",
    }
    assert "without an integration" not in caplog.text
    if hasattr(llm, "ToolAnnotations"):
        read_only = {tool.name for tool in instance.tools if tool.annotations.read_only}
        assert read_only == {"list_tags", "get_payload_guide"}


@pytest.mark.parametrize("who", ["no_context", "no_user", "read_only", "inactive_admin"])
async def test_tools_require_an_admin(
    hass: HomeAssistant, wolink_entry, hass_read_only_user, who: str
) -> None:
    llm_context = ctx()
    if who == "no_context":
        llm_context.context = None
    elif who == "read_only":
        llm_context = ctx(hass_read_only_user)
    elif who == "inactive_admin":
        user = await hass.auth.async_create_user("gone", group_ids=["system-admin"])
        await hass.auth.async_update_user(user, is_active=False)
        llm_context = ctx(user)
    for tool in ("list_tags", "get_payload_guide", "write_tag", "draft_automation"):
        args = (
            {"tag": ADDRESS, "payload": PAYLOAD}
            if tool in ("write_tag", "draft_automation")
            else {}
        )
        with pytest.raises(HomeAssistantError, match="administrators only"):
            await call_with(hass, llm_context, tool, args)


async def test_list_tags(hass: HomeAssistant, wolink_entry, hass_admin_user) -> None:
    device_id = device_id_of(hass)
    area = ar.async_get(hass).async_create("Kitchen")
    label = lr.async_get(hass).async_create("Fridge")
    dr.async_get(hass).async_update_device(device_id, area_id=area.id, labels={label.label_id})
    wolink_entry.runtime_data.write_lock = True

    result = await call(hass, hass_admin_user, "list_tags")
    (tag,) = result["tags"]
    assert tag["address"] == ADDRESS
    assert tag["label"] == "54200055"
    assert tag["device_id"] == device_id
    assert tag["area"] == "Kitchen" and tag["labels"] == ["Fridge"]
    assert (tag["width"], tag["height"]) == (296, 128)
    assert tag["colors"] == "BWRY"
    assert tag["palette"] == ["black", "white", "red", "yellow"]
    assert tag["write_lock"] is True
    json.dumps(result)

    for query in ("kitchen", "fridge", "00:55", "54200055"):
        assert len((await call(hass, hass_admin_user, "list_tags", query=query))["tags"]) == 1
    assert (await call(hass, hass_admin_user, "list_tags", query="garage"))["tags"] == []


async def test_resolve_tag(hass: HomeAssistant, wolink_entry, enable_bluetooth) -> None:
    second = await setup_entry(hass, address=ADDRESS2)
    resolve = llm_api.resolve_tag
    assert resolve(hass, ADDRESS) is wolink_entry
    assert resolve(hass, ADDRESS2.lower()) is second
    assert resolve(hass, ADDRESS2.replace(":", "")) is second
    assert resolve(hass, device_id_of(hass, ADDRESS2)) is second
    name = llm_api._device_name(hass, wolink_entry)
    with pytest.raises(HomeAssistantError, match="several tags"):
        resolve(hass, "Zhsunyco")  # both device names contain it
    assert resolve(hass, name) is wolink_entry
    assert resolve(hass, "54200077") is second  # label id
    with pytest.raises(HomeAssistantError, match="No tag matches") as err:
        resolve(hass, "nothing")
    assert ADDRESS in str(err.value) and ADDRESS2 in str(err.value)


async def test_payload_guide(hass: HomeAssistant, wolink_entry, hass_admin_user) -> None:
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    assert len(guide["elements"]) == len(_GUIDE_ELEMENTS)
    assert "text" in guide["all_types"] and "dlimg" in guide["all_types"]
    assert any(line.startswith("text: x*") for line in guide["elements"])
    full = await call(hass, hass_admin_user, "get_payload_guide", element="dlimg")
    assert {f["name"] for f in full["fields"]} >= {"url", "xsize", "mode", "visible"}
    with pytest.raises(HomeAssistantError, match="disallowed element"):
        await call(hass, hass_admin_user, "get_payload_guide", element="nope")


def test_guide_keys_exist_in_imagespec() -> None:
    from imagespec.registry import get_spec

    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        assert spec is not None, name
        for key in keys:
            assert spec.field(key) is not None, (name, key)


async def test_payload_xor_image(hass: HomeAssistant, wolink_entry, hass_admin_user) -> None:
    for args in ({}, {"payload": PAYLOAD, "image": png_data_url()}):
        with pytest.raises(HomeAssistantError, match="exactly one"):
            await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, **args)
    with pytest.raises(vol.Invalid):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="x")
    with pytest.raises(HomeAssistantError, match="empty"):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=[])


@pytest.mark.parametrize(
    "element",
    [
        {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": "/etc/passwd"},
        {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": "http://localhost/a.png"},
        {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": "file:///etc/hosts"},
        {
            "type": "group",
            "elements": [
                {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": "/etc/passwd"}
            ],
        },
        {"type": "nonsense"},
        {"type": "text", "x": 0},
    ],
)
async def test_bad_payloads_are_refused(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, element
) -> None:
    with pytest.raises(HomeAssistantError):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=[element])
    assert tag_writer.renders == []
    assert hass.data.get(_WRITES, {}) == {}


@pytest.mark.parametrize(
    "image", ["/etc/passwd", "http://localhost/a.png", "https://u:p@x.com/a", "data:text/plain,hi"]
)
async def test_bad_images_are_refused(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, image
) -> None:
    with pytest.raises(HomeAssistantError):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, image=image)


async def test_image_becomes_full_canvas_dlimg(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    url = png_data_url()
    result = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, image=url, dry_run=True)
    assert result["status"] == "preview" and result["canvas"] == {"width": 296, "height": 128}
    (render,) = tag_writer.renders
    assert render["untrusted"] is True
    assert render["payload"] == [
        {"type": "dlimg", "x": 0, "y": 0, "xsize": 296, "ysize": 128, "url": url, "mode": "fit"}
    ]
    await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, image=url, dry_run=True, rotate=90)
    assert tag_writer.renders[-1]["payload"][0]["xsize"] == 128
    assert tag_writer.renders[-1]["payload"][0]["ysize"] == 296
    assert tag_writer.renders[-1]["rotate"] == 90


async def test_unknown_key_is_a_warning(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    result = await call(
        hass,
        hass_admin_user,
        "write_tag",
        tag=ADDRESS,
        payload=[{"type": "text", "x": 0, "y": 0, "value": "a", "colour": "red"}],
        dry_run=True,
    )
    assert result["status"] == "preview" and "colour" in result["warnings"][0]


async def test_write_sends_and_rate_limits(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    prevent_duplicates(hass, wolink_entry)
    result = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    assert result["status"] == "written" and result["attempts"] == 1
    assert tag_writer.write_prepared.await_count == 1
    assert tag_writer.renders[0]["untrusted"] is True

    with pytest.raises(HomeAssistantError, match=r"retry after \d+ seconds"):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="write")
    # A dry run is not limited.
    dry = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True)
    assert dry["status"] == "preview"

    hass.data[_WRITES][wolink_entry.entry_id] -= 31
    again = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="guarded"
    )
    assert again["status"] == "duplicate"  # guarded: the same image is on the tag
    assert tag_writer.write_prepared.await_count == 1


async def test_modes_differ_by_write_lock_and_duplicate(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    prevent_duplicates(hass, wolink_entry)
    wolink_entry.runtime_data.write_lock = True
    locked = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="guarded"
    )
    assert locked["status"] == "locked"
    assert tag_writer.write_prepared.await_count == 0
    # Nothing was sent, so the rate limit is not used up: the default mode write goes through.
    sent = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    assert sent["status"] == "written"
    assert tag_writer.write_prepared.await_count == 1

    wolink_entry.runtime_data.write_lock = False
    hass.data[_WRITES][wolink_entry.entry_id] -= 31
    dup = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="guarded"
    )
    assert dup["status"] == "duplicate"
    hass.data.get(_WRITES, {}).pop(wolink_entry.entry_id, None)
    forced = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="write"
    )
    assert forced["status"] == "written"
    assert tag_writer.write_prepared.await_count == 2


async def test_failed_write_reports_error(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    tag_writer.write_result = fail("boom", connect=0.1)
    result = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    assert result["status"] == "failed" and "boom" in result["error"]
    assert result["attempts"] >= 1
    # The tag was tried, so the interval applies.
    with pytest.raises(HomeAssistantError, match="retry after"):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)


async def test_wait_timeout_and_background(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, monkeypatch
) -> None:
    release = asyncio.Event()

    async def hold(ble_device, preset, image, **kwargs):
        await release.wait()
        return ok(transfer=0.1)

    tag_writer.write_hook = hold
    monkeypatch.setattr(llm_api, "WAIT_TIMEOUT_S", 0.05)
    result = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    assert result["status"] == "in_progress"
    release.set()
    await settle(hass, lambda: wolink_entry.runtime_data.last_image_data is not None)
    assert wolink_entry.runtime_data.reports.last["success"] is True
    assert wolink_entry.runtime_data.last_image_data is not None

    # wait=False answers at once, the write still runs.
    hass.data[_WRITES][wolink_entry.entry_id] -= 31
    tag_writer.write_hook = None
    before = tag_writer.write_prepared.await_count
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, mode="write", wait=False
    )
    assert result["status"] == "in_progress"
    await settle(hass, lambda: tag_writer.write_prepared.await_count == before + 1)


async def test_stale_refund_does_not_erase_a_newer_write(hass: HomeAssistant, wolink_entry) -> None:
    writes = hass.data.setdefault(_WRITES, {})
    writes[wolink_entry.entry_id] = 200.0  # a newer call's stamp
    llm_api._refund(hass, wolink_entry, 100.0, None)  # an older call gives back
    assert writes[wolink_entry.entry_id] == 200.0
    llm_api._refund(hass, wolink_entry, None, 5.0)  # a dry run took nothing
    assert writes[wolink_entry.entry_id] == 200.0
    llm_api._refund(hass, wolink_entry, 200.0, 50.0)
    assert writes[wolink_entry.entry_id] == 50.0
    llm_api._refund(hass, wolink_entry, 50.0, None)
    assert wolink_entry.entry_id not in writes


async def test_dry_run_does_not_refund_a_real_write(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    stamp = hass.data[_WRITES][wolink_entry.entry_id]
    await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True)
    assert hass.data[_WRITES][wolink_entry.entry_id] == stamp


@pytest.mark.parametrize(
    ("target", "mode"),
    [("async_write_entry", {}), ("async_write_guarded_entry", {"mode": "guarded"})],
)
async def test_unexpected_error_becomes_an_error_and_refunds(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, target, mode
) -> None:
    def boom(*args, **kwargs):
        raise UnicodeError("label too long")

    tag_writer.write_hook = None
    with (
        patch.object(llm_api, target, side_effect=boom),
        pytest.raises(HomeAssistantError, match="UnicodeError"),
    ):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, **mode)
    assert wolink_entry.entry_id not in hass.data[_WRITES]


async def test_inline_image_is_checked_off_the_event_loop(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    jobs = []
    real = hass.async_add_executor_job

    def spy(func, *args):
        jobs.append(func)
        return real(func, *args)

    with patch.object(hass, "async_add_executor_job", spy):
        await call(
            hass, hass_admin_user, "write_tag", tag=ADDRESS, image=png_data_url(), dry_run=True
        )
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True)
    assert llm_api._check_image in jobs
    assert llm_api.validate_untrusted_payload in jobs


async def test_oversized_payload_is_refused(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    payload = [{"type": "text", "x": 0, "y": 0, "value": "a", "size": "99999"}]
    with pytest.raises(HomeAssistantError, match="limit"):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=payload)


async def test_dry_runs_are_rate_limited_per_tag(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MIN_DRY_RUN_INTERVAL_S", 5.0)
    first = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True
    )
    assert first["status"] == "preview"
    with pytest.raises(HomeAssistantError, match=r"Retry the dry run after \d+ seconds"):
        await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True)
    assert len(tag_writer.renders) == 1
    # A real write is not held up by it, and does not count as a dry run.
    sent = await call(hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD)
    assert sent["status"] == "written"
    hass.data[llm_api._DRY_RUNS][wolink_entry.entry_id] -= 6
    again = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=PAYLOAD, dry_run=True
    )
    assert again["status"] == "preview"


# ── Tag summary in descriptions ─────────────────────────────────────────


async def write_description(hass: HomeAssistant, user) -> tuple[str, str]:
    instance = await llm.async_get_api(hass, "ble_esl", ctx(user))
    (tool,) = (tool for tool in instance.tools if tool.name == "write_tag")
    return tool.description, instance.api_prompt


async def test_description_lists_tags_for_admin_only(
    hass: HomeAssistant, wolink_entry, hass_admin_user, hass_read_only_user
) -> None:
    description, prompt = await write_description(hass, hass_admin_user)
    assert f"({ADDRESS}) 296x128 BWRY black/white/red/yellow" in description
    assert "Tags:" not in prompt and ADDRESS not in prompt  # the prompt would repeat it
    assert description.startswith(llm_api.WriteTagTool.description)

    for user in (None, hass_read_only_user):
        description, prompt = await write_description(hass, user)
        assert description == llm_api.WriteTagTool.description
        assert prompt == llm_api.API_PROMPT
        assert ADDRESS not in description + prompt


async def test_description_without_tags_has_no_tag_line(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    with patch.object(llm_api, "_loaded_entries", return_value=[]):
        description, prompt = await write_description(hass, hass_admin_user)
    assert "Tags:" not in description and "Tags:" not in prompt


async def test_description_caps_the_tag_list(
    hass: HomeAssistant, wolink_entry, hass_admin_user, enable_bluetooth, monkeypatch
) -> None:
    await setup_entry(hass, address=ADDRESS2)
    monkeypatch.setattr(llm_api, "MAX_SUMMARY_TAGS", 1)
    description, _ = await write_description(hass, hass_admin_user)
    assert description.count("296x128") == 1
    assert "1 more: call list_tags" in description


async def test_description_survives_a_broken_tag(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    with patch.object(llm_api, "tag_info", side_effect=RuntimeError("boom")):
        description, _ = await write_description(hass, hass_admin_user)
    assert "Tags:" not in description


# ── Image warnings ──────────────────────────────────────────────────────


def data_url(size: tuple[int, int], color: Any = "red", noise: bool = False) -> str:
    image = Image.new("RGB", size, color)
    if noise:
        for x in range(size[0]):
            for y in range(size[1]):
                image.putpixel((x, y), ((x * 7) % 256, (y * 5) % 256, (x + y) % 256))
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


async def test_image_size_warning(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, image=data_url((256, 256)), dry_run=True
    )
    (warning,) = result["warnings"]
    assert "256x256" in warning and "296x128" in warning
    assert "fitted to 128x128" in warning
    assert warning.endswith("Redraw at 296x128 using only black, white, red, yellow, saved as PNG.")


async def test_image_color_warning(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    result = await call(
        hass,
        hass_admin_user,
        "write_tag",
        tag=ADDRESS,
        image=data_url((296, 128), noise=True),
        dry_run=True,
    )
    (warning,) = result["warnings"]
    assert (
        "not exactly black, white, red, yellow" in warning
        and "snapped to the nearest palette" in warning
    )
    assert "Redraw at 296x128" in warning


async def test_exact_image_has_no_warnings(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, image=data_url((296, 128)), dry_run=True
    )
    assert "warnings" not in result
    rotated = await call(
        hass,
        hass_admin_user,
        "write_tag",
        tag=ADDRESS,
        image=data_url((128, 296), "black"),
        rotate=90,
        dry_run=True,
    )
    assert "warnings" not in rotated


async def test_https_image_is_not_inspected(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    with patch.object(llm_api, "Image") as pil:
        result = await call(
            hass,
            hass_admin_user,
            "write_tag",
            tag=ADDRESS,
            image="https://example.com/a.png",
            dry_run=True,
        )
    pil.open.assert_not_called()
    assert "warnings" not in result


async def test_warnings_reach_in_progress_answers(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, image=data_url((10, 10)), wait=False
    )
    assert result["status"] == "in_progress" and "10x10" in result["warnings"][0]
    await settle(hass, lambda: hass.data[_WRITES])


async def test_dlimg_in_payload_is_inspected(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    def element(url: str, **extra: Any) -> dict[str, Any]:
        return {"type": "dlimg", "x": 0, "y": 0, "url": url, **extra}

    payload = [
        {
            "type": "group",
            "elements": [element(data_url((50, 50), noise=True), xsize=40, ysize=20)],
        },
        element(data_url((8, 8)), xsize=8, ysize=8),  # exact size, flat palette color
    ]
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=payload, dry_run=True
    )
    assert result["status"] == "preview"
    # imagespec stretches by default, so there is no letterboxing to announce.
    assert any("50x50" in w and "stretched to 40x20" in w for w in result["warnings"])
    assert any("not exactly" in w and "Redraw at 40x20" in w for w in result["warnings"])
    assert len(result["warnings"]) == 2


def test_dlimg_mode_and_rotate_decide_the_size_warning() -> None:
    url = data_url((50, 50))
    palette = ["black", "white", "red"]

    def warn(**kwargs: Any) -> list[str]:
        return llm_api._inspect_data_image(url, palette, "white", (40, 20), **kwargs)

    assert "fitted to 20x20" in warn(mode="fit")[0]
    assert "fitted to 20x20" in warn(mode="contain")[0]
    assert "scaled and cropped to 40x20" in warn(mode="fill")[0]
    assert "stretched to 40x20" in warn(mode="stretch")[0]
    # Rotating a quarter turn swaps the source size before resizing; other angles skip the check.
    rotated = llm_api._inspect_data_image(
        data_url((20, 40)), palette, "white", (40, 20), mode="fit", rotate=90
    )
    assert rotated == []
    assert llm_api._inspect_data_image(url, palette, "white", (40, 20), rotate=45) == []


async def test_float_dlimg_size_is_checked(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    payload = [
        {
            "type": "dlimg",
            "x": 0,
            "y": 0,
            "url": data_url((50, 50)),
            "xsize": 40.0,
            "ysize": 20.0,
            "mode": "fit",
        }
    ]
    result = await call(
        hass, hass_admin_user, "write_tag", tag=ADDRESS, payload=payload, dry_run=True
    )
    assert "fitted to 20x20" in result["warnings"][0]


def test_unreadable_inline_image_never_fails_the_inspection() -> None:
    warnings = llm_api._inspect_data_image("data:image/png;base64,AAAA", ["black"], "white", (1, 1))
    assert warnings == []


def test_jpeg_warning_says_it_cannot_keep_colors() -> None:
    buffer = BytesIO()
    image = Image.new("RGB", (64, 64), "white")
    for x in range(64):
        image.putpixel((x, x), (200, 30, 90))
    image.save(buffer, "JPEG", quality=30)
    url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
    (warning,) = llm_api._inspect_data_image(url, ["black", "white"], "white", (64, 64))
    assert "JPEG cannot keep exact colors" in warning and warning.endswith("saved as PNG.")


# ── draft_automation ─────────────────────────────────────────────────────

TRIGGER = {"trigger": "state", "entity_id": "sensor.temp"}


def temp_payload(value: str = "{{ states('sensor.temp') }} C") -> list[dict[str, Any]]:
    return [{"type": "text", "x": 0, "y": 0, "value": value, "size": 20}]


async def draft(hass, user, **args: Any) -> dict[str, Any]:
    args.setdefault("tag", ADDRESS)
    args.setdefault("payload", temp_payload())
    return await call(hass, user, "draft_automation", **args)


async def test_draft_automation_happy_path(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "21.5")
    result = await draft(hass, hass_admin_user, triggers=[TRIGGER], alias="Temp", rotate=90)
    assert result["status"] == "ok" and result["errors"] == []
    assert "warnings" not in result
    assert result["rendered_payload"][0]["value"] == "21.5 C"
    automation = result["automation"]
    assert automation["alias"] == "Temp"
    assert automation["triggers"] == [TRIGGER]
    action = automation["actions"][-1]
    assert action["action"] == "ble_esl.write"
    assert action["target"] == {"device_id": device_id_of(hass)}
    # The saved automation keeps the template, so the tag stays current.
    assert action["data"]["payload"][0]["value"] == "{{ states('sensor.temp') }} C"
    assert action["data"]["rotate"] == 90
    parsed = yaml.safe_load(result["automation_yaml"])
    assert parsed["actions"][-1]["action"] == "ble_esl.write"
    assert "Nothing was saved" in result["note"]


async def test_draft_automation_guarded_action(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    result = await draft(hass, hass_admin_user, triggers=[TRIGGER], mode="guarded")
    assert result["status"] == "ok"
    assert result["automation"]["actions"][-1]["action"] == "ble_esl.write_guarded"
    assert "action: ble_esl.write_guarded" in result["automation_yaml"]


async def test_draft_automation_template_problems(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.gone", "unavailable")
    payload = [
        *temp_payload("{{ states('sensor.missing') }}"),
        *temp_payload("{{ states('sensor.gone') }}"),
        *temp_payload("{{ undefined_thing.x }}"),
        *temp_payload("{{ 1 + }}"),
    ]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert "payload[2].value: unknown name `undefined_thing`" in result["errors"]
    assert any(e.startswith("payload[3].value: template error") for e in result["errors"])
    assert "payload[0].value: entity sensor.missing does not exist" in result["warnings"]
    assert "payload[1].value: sensor.gone is unavailable right now" in result["warnings"]
    assert "preview" not in result


async def test_draft_automation_reports_payload_errors(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    payload = [{"type": "text", "x": 0, "y": 0, "value": "{{ 1 }}", "size": 99999}]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("limit" in e for e in result["errors"])


async def test_draft_automation_invalid_trigger(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    result = await draft(hass, hass_admin_user, triggers=[{"trigger": "no_such_trigger"}])
    assert result["status"] == "invalid"
    assert any("rejects the automation" in e for e in result["errors"])


async def test_draft_automation_without_triggers_warns(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    result = await draft(hass, hass_admin_user)
    assert result["status"] == "ok"
    assert any(w.startswith("No triggers") for w in result["warnings"])
    assert result["automation"]["triggers"] == []


async def test_draft_automation_refuses_template_in_dlimg_url(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    payload = [{"type": "dlimg", "x": 0, "y": 0, "url": "{{ states('sensor.p') }}", "xsize": 8}]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("templates are not allowed in `url`" in e for e in result["errors"])


async def test_draft_automation_refuses_local_file(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    payload = [{"type": "dlimg", "x": 0, "y": 0, "url": "/config/www/a.png", "xsize": 8}]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid" and result["errors"]


async def test_draft_automation_adds_forecast_setup_action(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    value = "{{ fc['weather.home'].forecast[0].temperature }}"
    result = await draft(hass, hass_admin_user, payload=temp_payload(value), triggers=[TRIGGER])
    first, last = result["automation"]["actions"]
    assert first["action"] == "weather.get_forecasts"
    assert first["response_variable"] == "fc"
    assert last["action"] == "ble_esl.write"
    assert any("only exist when the automation runs" in w for w in result["warnings"])


async def test_draft_automation_preview_dry_runs(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    hass.states.async_set("sensor.temp", "21.5")
    result = await draft(hass, hass_admin_user, triggers=[TRIGGER], preview=True)
    assert result["status"] == "ok"
    assert result["preview"]["updated"] is True
    assert result["preview"]["image_entity"].startswith("image.")
    assert tag_writer.renders and tag_writer.write_prepared.await_count == 0


async def test_draft_automation_preview_is_rate_limited(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MIN_DRY_RUN_INTERVAL_S", 5.0)
    hass.states.async_set("sensor.temp", "21.5")
    first = await draft(hass, hass_admin_user, triggers=[TRIGGER], preview=True)
    assert first["preview"]["updated"] is True
    second = await draft(hass, hass_admin_user, triggers=[TRIGGER], preview=True)
    # The draft is still returned; only the preview is held back.
    assert second["status"] == "ok" and "preview" not in second
    assert any("preview skipped: Retry the dry run" in w for w in second["warnings"])
    assert len(tag_writer.renders) == 1


async def test_draft_automation_preview_skipped_on_errors(
    hass: HomeAssistant, wolink_entry, hass_admin_user, tag_writer
) -> None:
    payload = temp_payload("{{ nope.x }}")
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER], preview=True)
    assert result["status"] == "invalid"
    assert tag_writer.renders == []


async def test_draft_automation_unknown_tag_raises(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    with pytest.raises(HomeAssistantError, match="No tag matches"):
        await draft(hass, hass_admin_user, tag="nope")


async def test_payload_guide_describes_automations(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    text = " ".join(guide["rules"])
    assert "draft_automation" in text and "ble_esl.write" in text and "template" in text


HOME = "/config/secret.png"


def local_dlimg(**extra: Any) -> dict[str, Any]:
    return {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": HOME, **extra}


@pytest.mark.parametrize(
    "payload",
    [
        # A templated type can turn a text element into a dlimg at run time.
        [{**local_dlimg(), "type": "{{ 'dlimg' if is_state('sensor.t', 'on') else 'text' }}"}],
        # A templated `elements` can render to a list holding a dlimg.
        [{"type": "group", "elements": "{{ [{'type': 'dlimg', 'url': '/config/k.png'}] }}"}],
        [{"type": "group", "elements": ["{{ {'type': 'dlimg', 'url': '/config/k.png'} }}"]}],
        # So can a templated key.
        [{"type": "text", "x": 0, "y": 0, "value": "a", "{{ 'url' }}": "/config/k.png"}],
        # Any value of a dlimg.
        [local_dlimg(alt="{{ 1 }}")],
        [{**local_dlimg(), "url": "{{ '/config/k.png' }}"}],
    ],
)
async def test_draft_automation_refuses_structural_templates(
    hass: HomeAssistant, wolink_entry, hass_admin_user, payload
) -> None:
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("templates are not allowed" in e for e in result["errors"])


async def test_draft_automation_refuses_list_results_outside_data_fields(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    result = await draft(
        hass, hass_admin_user, payload=temp_payload("{{ [1, 2] }}"), triggers=[TRIGGER]
    )
    assert result["status"] == "invalid"
    assert any("renders a list or object" in e for e in result["errors"])
    # In a data field it is the point.
    payload = [{"type": "qrcode", "x": 0, "y": 0, "data": "{{ 'a' }}", "boxsize": 2}]
    ok = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert ok["status"] == "ok"


async def test_draft_automation_still_validates_elements_that_need_run_time_values(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    payload = [
        {"type": "text", "x": 0, "y": 0, "value": "hi", "size": 20},
        local_dlimg(alt="{{ fc['weather.home'] }}"),
    ]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("templates are not allowed" in e for e in result["errors"])
    # Without the template the local file is refused by the untrusted check.
    plain_dlimg = [local_dlimg(), *temp_payload("{{ fc['weather.home'].x }}")]
    result = await draft(hass, hass_admin_user, payload=plain_dlimg, triggers=[TRIGGER])
    assert result["status"] == "invalid" and result["errors"]


async def test_draft_automation_runtime_values_are_warnings_not_errors(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    payload = [
        *temp_payload("{{ trigger.to_state.state }}"),
        *temp_payload("{{ this.attributes.friendly_name }}"),
        *temp_payload("{{ my_var | float(0) }}"),
        *temp_payload("{{ fc['weather.home'].forecast[0].temperature }}"),
        # A plain word that is also a response variable's name is just text.
        *temp_payload("events {{ states('sensor.temp') }}"),
    ]
    result = await draft(
        hass, hass_admin_user, payload=payload, triggers=[TRIGGER], variables={"my_var": 3}
    )
    assert result["status"] == "ok", result["errors"]
    assert result["automation"]["variables"] == {"my_var": 3}
    runtime = [w for w in result["warnings"] if "only exist when the automation runs" in w]
    assert len(runtime) == 4
    assert result["rendered_payload"][4]["value"] == "events 1"
    # An undefined name that is none of those is still a mistake.
    typo = await draft(
        hass, hass_admin_user, payload=temp_payload("{{ nope.x }}"), triggers=[TRIGGER]
    )
    assert typo["status"] == "invalid"


async def test_draft_automation_render_budget(
    hass: HomeAssistant, wolink_entry, hass_admin_user, monkeypatch
) -> None:
    payload = [*temp_payload("{{ 1 }}"), *temp_payload("{{ 2 }}")]
    monkeypatch.setattr(llm_api, "MAX_TEMPLATES", 1)
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("More than 1 templates" in e for e in result["errors"])
    monkeypatch.setattr(llm_api, "MAX_TEMPLATES", 50)
    monkeypatch.setattr(llm_api, "RENDER_BUDGET_S", 0.0)
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert any("took over" in e for e in result["errors"])


async def test_draft_automation_warns_about_unknown_entities_in_triggers(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    result = await draft(
        hass,
        hass_admin_user,
        triggers=[
            {"trigger": "state", "entity_id": ["sensor.temp", "sensor.nope"]},
            {"trigger": "state", "entity_id": "sensor.nope3"},
        ],
        conditions=[{"condition": "state", "entity_id": "sensor.nope2", "state": "on"}],
    )
    assert result["status"] == "ok"
    warnings = result["warnings"]
    assert "triggers[0].entity_id: entity sensor.nope does not exist" in warnings
    assert "triggers[1].entity_id: entity sensor.nope3 does not exist" in warnings
    assert "conditions[0].entity_id: entity sensor.nope2 does not exist" in warnings
    assert not any("sensor.temp does not" in w for w in warnings)


HANGING = [
    "{{ ('a' * 28) | regex_match('(a+)+b') }}",
    "{{ states('sensor.t') | regex_replace('(a+)+b', '') }}",
    "{{ states('sensor.t') | regex_search('x') }}",
    "{{ states('sensor.t') | regex_findall('x') }}",
    "{{ states('sensor.t') | regex_findall_index('x') }}",
    "{{ states('sensor.t') is match('x') }}",
    "{% if states('sensor.t') is search('x') %}a{% endif %}",
    "{{ ['aaaaaaaaaaaaaaaaaaaaaaaaaaaa'] | select('match', '(a+)+b') | list }}",
    "{{ ['aaaaaaaaaaaaaaaaaaaaaaaaaaaa'] | map('regex_match', '(a+)+b') | list }}",
    "{{ (\"a\" * 26) | regex_match('(a+)+b') }}",
    "{{ 'a' * 100000000 }}",
    "{{ 100000000 * 'a' }}",
    "{% set s = 'ab' %}{{ (s * 100000000) | length }}",
    "{{ 9 ** 9 ** 9 ** 9 }}",
    "{{ '%999999999d' | format(1) }}",
    "{{ '%999999999d' % 1 }}",
    "{{ 'a' | center(1000000000) }}",
    "{{ 'a'.ljust(1000000000) }}",
    "{{ [1] | map('string') | map('center', 99999999) | list }}",
    # Growth by chained replace, a computed join separator and repeated doubling.
    "{{ 'a' | replace('a', 'aaaaaaaaaa') | replace('a', 'aaaaaaaaaa') | replace('a', 'aaaaaaaaaa') }}",
    "{% set s = range(1000) | join('aaaaaaaaaa') %}{{ range(10000) | join(s) | length }}",
    "{{ range(10) | join(range(3) | join('aaaaaaaaaa')) }}",
    "{% set a = 'aaaa' %}{% set b = a + a %}{% set c = b + b %}{{ c }}",
    "{{ 'a' ~ 'a' }}" + " " * 1000 + "{{ 1 }}",
    "{{ [1] | map('join', 'aaaaaaaaaaaaaaaa') | list }}",
    "{{ namespace(a=1).a }}",
    # One big string repeated by map arguments or loop variables.
    "{{ range(300) | map('iif', range(100000) | join(','), '') | join | length }}",
    "{{ [1] | map('iif', 'a', 'b') | list }}",
    "{% for s in [range(100000) | join(',')] %}{% for i in range(300) %}{{ s }}{% endfor %}{% endfor %}",
    "{{ range(99999) | list | length }}",
]


@pytest.mark.parametrize("template", HANGING)
async def test_draft_automation_does_not_evaluate_risky_templates(
    hass: HomeAssistant, wolink_entry, hass_admin_user, template
) -> None:
    """Never compiled or rendered: a catastrophic regex cannot be interrupted."""
    gaps: list[float] = []

    async def ticker() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = hass.async_create_background_task(ticker(), "ticker")
    try:
        # Compiling the original folds constants; only the inert placeholder may reach it.
        compile_original = Environment.compile

        def guarded_compile(env, source, *args, **kwargs):
            assert source != template
            return compile_original(env, source, *args, **kwargs)

        with patch.object(Environment, "compile", guarded_compile):
            result = await draft(
                hass, hass_admin_user, payload=temp_payload(template), triggers=[TRIGGER]
            )
    finally:
        task.cancel()
    assert result["status"] == "ok", result["errors"]
    assert any("not previewed: uses" in w for w in result["warnings"])
    # The template is kept as written, for a person to read.
    assert result["automation"]["actions"][-1]["data"]["payload"][0]["value"] == template
    # A loose second check; the real one is that nothing was compiled.
    assert max(gaps, default=0) < 2.0


async def test_draft_automation_does_not_compile_risky_templates_in_validation(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    """Home Assistant's own validation compiles templates; it only sees safe ones."""
    seen: list[dict[str, Any]] = []
    real = llm_api._validate_automation

    async def spy(hass_, automation):
        seen.append(automation)
        return await real(hass_, automation)

    risky = "{{ ('a' * 26) | regex_match('(a+)+b') }}"
    with patch.object(llm_api, "_validate_automation", spy):
        await draft(
            hass,
            hass_admin_user,
            payload=temp_payload(risky),
            triggers=[{"trigger": "template", "value_template": risky}],
        )
        # Structural refusal: the whole payload is left out.
        await draft(
            hass,
            hass_admin_user,
            payload=[{"type": "text", "x": 0, "y": 0, "value": risky, "{{ 'k' }}": 1}],
            triggers=[TRIGGER],
        )
    assert risky not in json.dumps(seen[0])
    assert seen[1]["actions"][-1]["data"]["payload"] == []


async def test_draft_automation_allowlisted_templates_are_rendered(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "21.456", {"friendly_name": "Temp"})
    payload = [
        *temp_payload("{{ states('sensor.temp') | float | round(1) }}"),
        *temp_payload("{{ state_attr('sensor.temp', 'friendly_name') | upper }}"),
        *temp_payload("{{ now().strftime('%H') | int(0) >= 0 }}"),
        *temp_payload("{% if 1 > 0 %}ab{% endif %}"),
        *temp_payload("{{ [0, 1, 2] | select | list | length }}"),
    ]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "ok", result["errors"]
    assert "warnings" not in result
    values = [element["value"] for element in result["rendered_payload"]]
    assert values[0] == 21.5 and values[1] == "TEMP" and values[3] == "ab"
    assert values[4] == 2


async def test_draft_automation_stubs_do_not_hide_real_template_errors(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    for template in (
        "{{ trigger.to_state.state }} {{ typo_name.x }}",
        "{{ trigger.to_state.state }} {{ typo_name }}",
        "{{ trigger.to_state.state }} {{ 1 + }}",
        "{{ trigger.to_state.state }} {{ stats('sensor.temp') }}",
    ):
        result = await draft(
            hass, hass_admin_user, payload=temp_payload(template), triggers=[TRIGGER]
        )
        assert result["status"] == "invalid", template
        assert any("template error" in e or "unknown name" in e for e in result["errors"]), template
    # What a stub can answer is fine: arithmetic, comparison, iteration, filters.
    fine = temp_payload(
        "{{ (trigger.to_state.state | float(0) + 1) }} {{ 'a' if trigger.to_state.state > 3 else 'b' }}"
        " {% if trigger.ids %}{{ trigger.ids }}{% endif %}{{ this.state | round(1) }}"
    )
    result = await draft(hass, hass_admin_user, payload=fine, triggers=[TRIGGER])
    assert result["status"] == "ok", result["errors"]


async def test_draft_automation_converters_given_run_time_values_are_warnings(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    template = "{{ as_timestamp(trigger.to_state.last_changed) | timestamp_custom('%H:%M') }}"
    result = await draft(hass, hass_admin_user, payload=temp_payload(template), triggers=[TRIGGER])
    assert result["status"] == "ok", result["errors"]
    assert any("not previewed" in w for w in result["warnings"])
    # An unknown function is a mistake, found without evaluating anything.
    result = await draft(
        hass,
        hass_admin_user,
        payload=temp_payload("{{ stats('sensor.temp') }}"),
        triggers=[TRIGGER],
    )
    assert result["status"] == "invalid"
    assert "payload[0].value: unknown name `stats`" in result["errors"]
    # A name that exists but is not evaluated stays a warning.
    result = await draft(
        hass,
        hass_admin_user,
        payload=temp_payload("{% if 1 %}a{% endif %}{{ namespace }}"),
        triggers=[TRIGGER],
    )
    assert result["status"] == "ok", result["errors"]


async def test_draft_automation_join_with_short_constant_separator_is_evaluated(
    hass: HomeAssistant, wolink_entry, hass_admin_user
) -> None:
    hass.states.async_set("sensor.temp", "1")
    payload = [
        *temp_payload("{{ ['x', 'y'] | join('-') }}"),
        *temp_payload("{{ [1, 2] | join }}"),
        *temp_payload("{% if 1 %}1{% endif %}"),
        *temp_payload("{{ foo if foo is defined else 'n' }}"),
        *temp_payload("{{ foo | default('m') }}"),
        *temp_payload("{{ [0, 1, 2] | select('gt', 1) | list | length }}"),
    ]
    result = await draft(hass, hass_admin_user, payload=payload, triggers=[TRIGGER])
    assert result["status"] == "ok", result["errors"]
    assert [e["value"] for e in result["rendered_payload"]] == ["x-y", 12, 1, "n", "m", 1]


@pytest.mark.parametrize(
    "template",
    [
        "{{ foo.bar | default('m') }}",
        "{{ foo | default('a') }} {{ foo.x }}",
        "{{ foo.bar | default('a') }} {{ states('sensor.gone') | float }}",
    ],
)
async def test_draft_automation_default_does_not_hide_undefined_names(
    hass: HomeAssistant, wolink_entry, hass_admin_user, template
) -> None:
    """`default` only covers the name it is applied to, not an attribute of it."""
    result = await draft(hass, hass_admin_user, payload=temp_payload(template), triggers=[TRIGGER])
    assert result["status"] == "invalid"
    assert any("foo" in e for e in result["errors"])


async def test_draft_reports_unsafe_condition_template(hass, wolink_entry, hass_admin_user):
    result = await draft(
        hass,
        hass_admin_user,
        conditions=[
            {
                "condition": "template",
                "value_template": "{{ states('sensor.temp') | nonexistent_filter }}",
            }
        ],
    )
    assert result["status"] == "invalid"
    assert any(
        "conditions[0].value_template" in error and "nonexistent_filter" in error
        for error in result["errors"]
    )
    assert any("conditions[0].value_template" in warning for warning in result["warnings"])


async def test_draft_overflow_counts(hass, wolink_entry, hass_admin_user):
    triggers = [{"trigger": "state", "entity_id": f"sensor.missing_{index}"} for index in range(25)]
    result = await draft(hass, hass_admin_user, triggers=triggers)
    assert len(result["warnings"]) == 21
    assert result["warnings"][-1] == "6 more warnings omitted"

    bad = [{"trigger": "state", "entity_id": index} for index in range(25)]
    result = await draft(hass, hass_admin_user, triggers=bad)
    assert len(result["errors"]) == 21
    assert result["errors"][-1] == "6 more errors omitted"


async def test_draft_invalid_scalar_entity_id(hass, wolink_entry, hass_admin_user):
    result = await draft(hass, hass_admin_user, triggers=[{"trigger": "state", "entity_id": 123}])
    assert result["status"] == "invalid"
    assert any("entity_id" in error for error in result["errors"])


async def test_validation_copy_preserves_colliding_keys(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template

    env = Template("", hass)._env
    automation = {
        "variables": {
            "{{ 1 * 2 }}": "first",
            "__unchecked_key_0__": "static",
            "{{ 3 * 4 }}": "last",
        },
        "actions": [{"data": {"payload": []}}],
    }
    safe, errors, warnings = await hass.async_add_executor_job(
        llm_api._validation_copy, env, automation, False
    )
    assert not errors
    assert set(safe["variables"].values()) == {"first", "static", "last"}
    assert len(warnings) == 2


async def test_validation_copy_payload_warnings(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template

    env = Template("", hass)._env
    unsafe = "{{ 1 * 2 }}"
    automation = {"actions": [{"data": {"payload": [{"type": "text", "value": unsafe}]}}]}
    safe, errors, warnings = await hass.async_add_executor_job(
        llm_api._validation_copy, env, automation, False
    )
    # The renderer already warns about payload templates; no second warning here.
    assert not errors
    assert not warnings
    assert safe["actions"][0]["data"]["payload"][0]["value"] == "{{ 0 }}"

    unknown = {"actions": [{"data": {"payload": [{"value": "{{ 1 | nope }}"}]}}]}
    _, errors, warnings = await hass.async_add_executor_job(
        llm_api._validation_copy, env, unknown, False
    )
    assert any("unknown filter `nope`" in error for error in errors)
    assert not warnings


async def test_validation_copy_skips_refused_payload(hass: HomeAssistant) -> None:
    from homeassistant.helpers.template import Template

    env = Template("", hass)._env
    automation = {"actions": [{"data": {"payload": [{"value": "{{ 1 | nope }}{{ 1 * 2 }}"}]}}]}
    safe, errors, warnings = await hass.async_add_executor_job(
        llm_api._validation_copy, env, automation, True
    )
    assert not errors
    assert not warnings
    assert safe["actions"][0]["data"]["payload"] == []


async def test_draft_nested_invalid_entity_id(hass, wolink_entry, hass_admin_user):
    result = await draft(
        hass,
        hass_admin_user,
        triggers=[TRIGGER],
        conditions=[
            {
                "condition": "and",
                "conditions": [{"condition": "state", "entity_id": 123, "state": "on"}],
            }
        ],
    )
    assert result["status"] == "invalid"
    assert any("conditions[0].conditions[0].entity_id" in error for error in result["errors"])


async def test_draft_unsafe_trigger_duration_is_neutralized(hass, wolink_entry, hass_admin_user):
    result = await draft(
        hass,
        hass_admin_user,
        triggers=[{"trigger": "state", "entity_id": "sensor.temp", "for": "{{ 60 * 2 }}"}],
    )
    assert result["status"] == "ok", result["errors"]
    assert any("triggers[0].for" in warning for warning in result["warnings"])
