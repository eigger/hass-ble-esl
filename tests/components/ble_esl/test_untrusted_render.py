"""Rendering an LLM-written payload in a resource-limited child process."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from imagespec.untrusted import Sandbox, SandboxError
from PIL import Image, ImageChops
import pytest

from custom_components.ble_esl import renderer, untrusted_render
from custom_components.ble_esl.esl_ble.base import DevicePreset
from custom_components.ble_esl.renderer import render_image
from custom_components.ble_esl.untrusted_render import POLICY, get_sandbox, render_untrusted

PRESET = DevicePreset("t", "T", 128, 64, "BWRY")
PAYLOAD = [
    {"type": "rectangle", "x_start": 2, "y_start": 2, "x_end": 60, "y_end": 30, "fill": "red"},
    {"type": "text", "x": 4, "y": 36, "value": "Milk 1.99", "size": 16, "color": "black"},
    {"type": "line", "x_start": 0, "x_end": 100, "y_start": 50, "dash": [4, 2], "fill": "yellow"},
]
linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="RLIMIT_AS is only enforced on Linux"
)


@pytest.fixture(autouse=True)
def sockets(socket_enabled):
    """asyncio subprocesses use socket pairs."""


async def test_worker_renders_what_the_process_renders(hass: HomeAssistant) -> None:
    for rotate in (0, 90):
        image = await render_untrusted(hass, PRESET, PAYLOAD, rotate=rotate, background="white")
        expected = await hass.async_add_executor_job(
            lambda rotate=rotate: render_image(hass, PRESET, PAYLOAD, rotate=rotate)
        )
        assert image.size == expected.size == (128, 64)
        assert ImageChops.difference(image, expected).getbbox() is None


async def test_refusals_surface_as_home_assistant_errors(hass: HomeAssistant) -> None:
    # Past the static checks (a plain https URL), the worker's own fetcher refuses a private host.
    element = {
        "type": "dlimg",
        "x": 0,
        "y": 0,
        "xsize": 8,
        "ysize": 8,
        "url": "https://127.0.0.1/a.png",
    }
    with pytest.raises(HomeAssistantError, match="not a public address"):
        await render_untrusted(hass, PRESET, [element])
    with pytest.raises(HomeAssistantError, match="not allowed"):
        await render_untrusted(hass, PRESET, [{"type": "shell"}])


async def test_a_refused_payload_never_reads_the_recorder(hass: HomeAssistant) -> None:
    with (
        patch.object(untrusted_render, "prefetch_history", AsyncMock()) as prefetch,
        pytest.raises(HomeAssistantError, match="not allowed"),
    ):
        await render_untrusted(hass, PRESET, [{"type": "shell"}])
    prefetch.assert_not_called()


async def test_sandbox_failures_surface_as_home_assistant_errors(hass: HomeAssistant) -> None:
    with (
        patch.object(Sandbox, "render", AsyncMock(side_effect=SandboxError("it broke"))),
        pytest.raises(HomeAssistantError, match="it broke"),
    ):
        await render_untrusted(hass, PRESET, PAYLOAD)


async def test_one_sandbox_per_instance_with_the_integration_policy(hass: HomeAssistant) -> None:
    sandbox = get_sandbox(hass)
    assert get_sandbox(hass) is sandbox
    assert sandbox.policy is POLICY
    assert POLICY.user_agent == "HomeAssistant-ble_esl"
    assert sandbox.font_dirs[0].endswith("fonts")
    assert sandbox.font_dirs[1] == hass.config.path("www/fonts")


async def test_render_options_reach_the_sandbox(hass: HomeAssistant) -> None:
    history = {"sensor.a": [{"state": "1", "last_changed": "2026-01-01T00:00:00+00:00"}]}
    render = AsyncMock(return_value=Image.new("RGB", (64, 128), "white"))
    with (
        patch.object(untrusted_render, "prefetch_history", AsyncMock(return_value=history)),
        patch.object(Sandbox, "render", render),
    ):
        await render_untrusted(hass, PRESET, PAYLOAD, rotate=90, background="black")
        await render_untrusted(
            hass, DevicePreset("t", "T", 128, 64, "BW"), PAYLOAD, background="white"
        )
    first, second = render.await_args_list
    assert first.args == (PAYLOAD, 128, 64)  # the unrotated canvas
    assert first.kwargs == {
        "palette": ["black", "white", "red", "yellow"],
        "rotate": 90,
        "background": "black",
        "history": history,
    }
    assert second.kwargs["palette"] == ["black", "white"]
    assert second.kwargs["rotate"] == 0


async def test_renders_run_one_at_a_time(hass: HomeAssistant) -> None:
    running = 0
    peak = 0

    async def fake_run(self, job, timeout=None):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        buffer = __import__("io").BytesIO()
        Image.new("RGB", (128, 64), "white").save(buffer, "PNG")
        return buffer.getvalue()

    with patch.object(Sandbox, "run_job", fake_run):
        images = await asyncio.gather(*(render_untrusted(hass, PRESET, PAYLOAD) for _ in range(4)))
    assert len(images) == 4
    assert peak == 1


async def test_history_is_read_one_render_at_a_time(hass: HomeAssistant) -> None:
    # The recorder history is fetched under the render lock, so concurrent requests
    # never hold several windows of history (or read the recorder) at once.
    running = 0
    peak = 0

    async def slow_prefetch(hass, payload):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return {}

    render = AsyncMock(return_value=Image.new("RGB", (128, 64), "white"))
    with (
        patch.object(untrusted_render, "prefetch_history", slow_prefetch),
        patch.object(Sandbox, "render", render),
    ):
        await asyncio.gather(*(render_untrusted(hass, PRESET, PAYLOAD) for _ in range(4)))
    assert render.await_count == 4
    assert peak == 1


async def test_history_is_prefetched_for_plots(hass: HomeAssistant) -> None:
    now = dt_util.utcnow()
    head = SimpleNamespace(state="10", last_changed=now - timedelta(hours=3))
    samples = [
        head,
        {"state": "12", "last_changed": (now - timedelta(hours=2)).isoformat()},
        {"state": "20", "last_changed": (now - timedelta(hours=1)).isoformat()},
        {"state": "15", "last_changed": now - timedelta(minutes=5)},
    ]
    asked = {}

    def fake_states(hass, **kwargs):
        asked.update(kwargs)
        return {kwargs["entity_ids"][0]: samples}

    async def on_recorder(hass, func):
        return func()

    plot = {
        "type": "plot",
        "data": [{"entity": "sensor.a", "color": "red"}],
        "x_start": 0,
        "y_start": 0,
        "x_end": 127,
        "y_end": 63,
        "duration": 4 * 3600,
    }
    group = {"type": "group", "x": 0, "y": 0, "width": 128, "height": 64, "elements": [plot]}
    with (
        patch.object(renderer, "get_significant_states", fake_states),
        patch.object(renderer, "_run_on_recorder", on_recorder),
    ):
        history = await renderer.prefetch_history(hass, [group])
        image = await render_untrusted(hass, PRESET, [group])
        assert await renderer.prefetch_history(hass, PAYLOAD) == {}
    assert asked["entity_ids"] == ["sensor.a"]
    assert asked["start_time"] <= now - timedelta(hours=4) + timedelta(minutes=1)
    assert [row["state"] for row in history["sensor.a"]] == ["10", "12", "20", "15"]
    assert all(isinstance(row["last_changed"], str) for row in history["sensor.a"])
    assert image.getbbox() is not None
    assert ImageChops.difference(image, Image.new("RGB", image.size, "white")).getbbox()


async def test_history_is_read_one_entity_at_a_time_and_thinned(
    hass: HomeAssistant, monkeypatch
) -> None:
    now = dt_util.utcnow()
    held = []  # results still referenced when the next query starts

    def fake_states(hass, **kwargs):
        (entity,) = kwargs["entity_ids"]  # never more than one
        held.append(len(held))
        return {
            entity: [
                {"state": str(i), "last_changed": (now - timedelta(seconds=1000 - i)).isoformat()}
                for i in range(1000)
            ]
        }

    async def on_recorder(hass, func):
        return func()

    monkeypatch.setattr(renderer, "MAX_HISTORY_SAMPLES", 100)
    plot = {"type": "plot", "data": [{"entity": f"sensor.e{i}"} for i in range(4)]}
    with (
        patch.object(renderer, "get_significant_states", fake_states),
        patch.object(renderer, "_run_on_recorder", on_recorder),
    ):
        history = await renderer.prefetch_history(hass, [plot])
    assert len(held) == 4
    assert sorted(history) == [f"sensor.e{i}" for i in range(4)]
    assert all(len(rows) <= 100 for rows in history.values())
    assert all(rows[0]["state"] == "0" for rows in history.values())


@linux_only
async def test_the_largest_allowed_payload_renders_within_the_limits(
    hass: HomeAssistant,
) -> None:
    import base64
    import io

    side = int(POLICY.max_image_pixels**0.5) - 1
    source = Image.new("RGB", (side, side), "red")
    buffer = io.BytesIO()
    source.save(buffer, "PNG")
    assert buffer.tell() < 5 * 1024 * 1024
    url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    element = {
        "type": "dlimg",
        "x": 0,
        "y": 0,
        "xsize": 1600,
        "ysize": 1200,
        "url": url,
        "mode": "fit",
    }
    big = DevicePreset("big", "Big", 1600, 1200, "BWRY")
    image = await render_untrusted(hass, big, [element])
    assert image.size == (1600, 1200)
    # A free-angle group is lowered to an image of its own in the worker, the heaviest path.
    group = {
        "type": "group",
        "x": 0,
        "y": 0,
        "width": 1600,
        "height": 1200,
        "rotate": 45,
        "elements": [element],
    }
    assert (await render_untrusted(hass, big, [group])).size == (1600, 1200)
