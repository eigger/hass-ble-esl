"""Rendering an LLM-written payload in a resource-limited child process."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import resource
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from PIL import Image, ImageChops
import pytest

from custom_components.ble_esl import renderer, untrusted_render
from custom_components.ble_esl.esl_ble.base import DevicePreset
from custom_components.ble_esl.renderer import render_image
from custom_components.ble_esl.untrusted_render import render_untrusted, run_worker

PRESET = DevicePreset("t", "T", 128, 64, "BWRY")
PAYLOAD = [
    {"type": "rectangle", "x_start": 2, "y_start": 2, "x_end": 60, "y_end": 30, "fill": "red"},
    {"type": "text", "x": 4, "y": 36, "value": "Milk 1.99", "size": 16, "color": "black"},
    {"type": "line", "x_start": 0, "x_end": 100, "y_start": 50, "dash": [4, 2], "fill": "yellow"},
]
linux_only = pytest.mark.skipif(
    sys.platform != "linux", reason="RLIMIT_AS is only enforced on Linux"
)


def job(payload=None, **extra):
    return {
        "payload": PAYLOAD if payload is None else payload,
        "width": 128,
        "height": 64,
        "colors": "BWRY",
        "rotate": 0,
        "background": "white",
        "font_dirs": [],
        "history": {},
        "cafile": None,
        **extra,
    }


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


async def test_worker_refuses_what_the_validator_would_not_let_through(
    hass: HomeAssistant,
) -> None:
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
    # And without the worker's validator, a local file is still refused by the renderer.
    local = {**element, "url": "/etc/hosts"}
    with pytest.raises(HomeAssistantError, match="local file paths are disabled"):
        await run_worker(job([local], validate=False))
    with pytest.raises(HomeAssistantError, match="not allowed"):
        await render_untrusted(hass, PRESET, [{"type": "shell"}])


async def test_worker_validates_again(hass: HomeAssistant) -> None:
    bomb = [{"type": "text", "x": 0, "y": 0, "value": "W" * 5000, "size": 4000}]
    with pytest.raises(HomeAssistantError, match="characters"):
        await run_worker(job(bomb))


@linux_only
async def test_memory_bomb_is_stopped_in_the_child(hass: HomeAssistant) -> None:
    # Past the static validator on purpose: this is what the limit is for.
    bomb = [
        {
            "type": "text",
            "x": 0,
            "y": 0,
            "value": ("W" * 20 + "\n") * 95,
            "size": 200,
            "spacing": 1200,
            "rotation": 45,
        }
    ]
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    with pytest.raises(HomeAssistantError, match=r"memory|stopped|failed"):
        await run_worker(job(bomb, validate=False))
    grown_mb = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) / 1024
    assert grown_mb < 200


def fake_worker(tmp_path, body: str):
    path = tmp_path / "worker.py"
    path.write_text(textwrap.dedent(body))
    return patch.object(untrusted_render, "WORKER", path)


async def test_slow_render_times_out_and_is_killed(tmp_path) -> None:
    pid_file = tmp_path / "pid"
    with fake_worker(
        tmp_path,
        f"""
        import os, sys, time
        open({str(pid_file)!r}, "w").write(str(os.getpid()))
        time.sleep(60)
        """,
    ):
        started = asyncio.get_running_loop().time()
        with pytest.raises(HomeAssistantError, match=r"longer than 0\.5 seconds"):
            await run_worker(job(), timeout=0.5)
    assert asyncio.get_running_loop().time() - started < 5
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        import os

        os.kill(pid, 0)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("import sys; sys.stderr.write('ERROR: nope\\n'); sys.exit(2)", "nope"),
        ("import sys; sys.exit(3)", "out of memory"),
        ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "stopped"),
        ("import sys; sys.stdout.buffer.write(b'x' * (17 * 1024 * 1024))", "too much output"),
        ("import sys; sys.exit(9)", "failed"),
    ],
)
async def test_worker_failures_have_clear_messages(tmp_path, body, message) -> None:
    with fake_worker(tmp_path, body), pytest.raises(HomeAssistantError, match=message):
        await run_worker(job())


async def test_renders_run_one_at_a_time(hass: HomeAssistant) -> None:
    running = 0
    peak = 0

    async def fake_run(job, timeout=20.0):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        buffer = __import__("io").BytesIO()
        Image.new("RGB", (128, 64), "white").save(buffer, "PNG")
        return buffer.getvalue()

    with patch.object(untrusted_render, "run_worker", fake_run):
        images = await asyncio.gather(*(render_untrusted(hass, PRESET, PAYLOAD) for _ in range(4)))
    assert len(images) == 4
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
        return {"sensor.a": samples}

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


async def test_plot_without_prefetched_history_is_an_error(hass: HomeAssistant) -> None:
    plot = {"type": "plot", "data": [{"entity": "sensor.secret"}], "x_end": 127, "y_end": 63}
    with pytest.raises(HomeAssistantError, match="no recorded data"):
        await run_worker(job([plot]))
