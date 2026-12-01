import asyncio
import concurrent.futures
from dataclasses import replace
from datetime import timedelta
import logging
import math
import os
import threading
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.dt import utcnow
from imagespec import RenderContext, RenderError, render
from imagespec.untrusted import (
    DEFAULT_FONT,
    PALETTES,
    encode_png,  # noqa: F401 - re-exported for the services and the designer
    make_font_resolver,
    prepare_elements,
)
from PIL import Image

_LOGGER = logging.getLogger(__name__)

# How long a render thread waits for the recorder to answer one history query.
HISTORY_TIMEOUT_S = 60


async def _run_on_recorder(hass, func):
    return await get_instance(hass).async_add_executor_job(func)


def _make_context(hass, *, default_font, palette):
    font_resolver = make_font_resolver(
        [os.path.join(os.path.dirname(__file__), "fonts"), hass.config.path("www/fonts")]
    )

    def history_provider(entity_ids, start, end):
        """Read history on the recorder's executor, as Home Assistant requires.

        The render runs on a generic executor thread (CPU-bound, so it must not
        hold the recorder's database thread); only the query is handed over, and
        this thread waits for it. Callers must therefore be off the event loop, as every
        render already is; on the loop this would block the very thing it waits for.
        """
        if hass.loop_thread_id == threading.get_ident():
            raise RuntimeError("render_image must run in an executor, not on the event loop")

        def query():
            return get_significant_states(
                hass,
                start_time=start,
                entity_ids=list(entity_ids),
                significant_changes_only=False,
                minimal_response=True,
                no_attributes=False,
            )

        future = asyncio.run_coroutine_threadsafe(_run_on_recorder(hass, query), hass.loop)
        try:
            return future.result(HISTORY_TIMEOUT_S)
        except concurrent.futures.TimeoutError as err:
            future.cancel()
            raise HomeAssistantError("Timed out reading history from the recorder") from err

    return RenderContext(
        font_resolver=font_resolver,
        history_provider=history_provider,
        default_font=default_font,
        palette=palette,
        allow_local_images=True,
    )


def _plots(payload: Any) -> list[dict[str, Any]]:
    """Every `plot` element of a payload, containers' children included."""
    found: list[dict[str, Any]] = []
    if isinstance(payload, list):
        for item in payload:
            found.extend(_plots(item))
    elif isinstance(payload, dict):
        if payload.get("type") == "plot":
            found.append(payload)
        found.extend(_plots(payload.get("elements")))
    return found


MAX_HISTORY_SAMPLES = 5000
"""Samples per entity handed to the untrusted render worker."""


async def prefetch_history(hass, payload) -> dict[str, list[dict[str, str]]]:
    """The recorder history the `plot` elements of a payload will ask for.

    The untrusted render worker has no Home Assistant, so it is handed this
    beforehand and serves nothing else. One entity is read at a time, over
    the longest window of the plots (at most a day).
    """
    plots = _plots(payload)
    entities = sorted(
        {
            str(series["entity"])
            for plot in plots
            for series in plot.get("data") or []
            if isinstance(series, dict) and "entity" in series
        }
    )
    if not entities:
        return {}
    seconds = 0.0
    for plot in plots:
        try:
            seconds = max(seconds, float(plot.get("duration", 86400)))
        except (TypeError, ValueError):
            seconds = max(seconds, 86400.0)
    seconds = min(seconds, 86400.0)  # the most an untrusted plot may ask for
    start = utcnow() - timedelta(seconds=seconds)

    history: dict[str, list[dict[str, str]]] = {}
    for entity in entities:
        # One entity at a time, thinned before the next is read: the most that is ever
        # in memory is one entity's window, not every sensor's full-resolution history.
        def query(entity: str = entity):
            return get_significant_states(
                hass,
                start_time=start,
                entity_ids=[entity],
                significant_changes_only=False,
                minimal_response=True,
                no_attributes=False,
            )

        try:
            raw = await asyncio.wait_for(_run_on_recorder(hass, query), HISTORY_TIMEOUT_S)
        except TimeoutError as err:
            raise HomeAssistantError("Timed out reading history from the recorder") from err
        for name, samples in raw.items():
            step = max(1, len(samples) // MAX_HISTORY_SAMPLES + 1)
            rows = []
            for sample in samples[::step]:
                if isinstance(sample, dict):
                    state, changed = sample.get("state"), sample.get("last_changed")
                else:
                    state, changed = sample.state, sample.last_changed
                if changed is None:
                    continue
                rows.append(
                    {
                        "state": str(state),
                        "last_changed": changed.isoformat()
                        if hasattr(changed, "isoformat")
                        else str(changed),
                    }
                )
            history[name] = rows
        del raw
    return history


def oriented_preset(preset, rotation):
    """Logical canvas dimensions for a tag mounted sideways."""
    if rotation % 180:
        return replace(preset, width=preset.height, height=preset.width)
    return preset


def rotated_size(width, height, angle):
    """Expanded Pillow rotation dimensions, without allocating a pixel surface."""
    angle = angle % 360
    if angle % 90 == 0:
        return (height, width) if angle in (90, 270) else (width, height)
    sine = abs(round(math.sin(math.radians(angle)), 15))
    cosine = abs(round(math.cos(math.radians(angle)), 15))
    extent_x, extent_y = width * cosine + height * sine, width * sine + height * cosine
    return (
        math.ceil(width / 2 + extent_x / 2) - math.floor(width / 2 - extent_x / 2),
        math.ceil(height / 2 + extent_y / 2) - math.floor(height / 2 - extent_y / 2),
    )


def prepare_payload(hass, preset, payload):
    """Produce a portable payload for export; call in an executor."""
    palette = PALETTES.get(preset.colors, ["black", "white", "red", "yellow"])
    return prepare_elements(
        payload, _make_context(hass, default_font=DEFAULT_FONT, palette=palette)
    )


def render_image(
    hass,
    preset,
    payload,
    *,
    rotate: int = 0,
    background: str = "white",
) -> Image.Image:
    """Render an imagespec payload for the device preset (CPU-bound; run in an executor)."""
    colors = getattr(preset, "colors", "BWRY")
    palette = PALETTES.get(colors, ["black", "white", "red", "yellow"])

    try:
        return render(
            payload=prepare_payload(hass, preset, payload),
            width=preset.width,
            height=preset.height,
            rotate=int(rotate),
            rotate_mode="canvas",  # ESL panel: fixed resolution, background rotates
            background=background,
            dither=False,
            context=_make_context(hass, default_font=DEFAULT_FONT, palette=palette),
        )
    except RenderError as err:
        raise HomeAssistantError(str(err)) from err
