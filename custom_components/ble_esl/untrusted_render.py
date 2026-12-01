"""Home Assistant glue for rendering a payload a language model wrote.

The safety layer (static limits, public-only image fetching, the resource-limited
child process) lives in `imagespec.untrusted`; this module only supplies the
integration's policy, fonts and recorder history, and turns its errors into
`HomeAssistantError`. Renders run one at a time per Home Assistant instance, dry
runs included, and the recorder history of the next one is read only when its turn
comes (at most one render's history is held at once).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey
from imagespec import RenderError
from imagespec.untrusted import (
    DEFAULT_POLICY,
    PALETTES,
    Sandbox,
    validate_untrusted_payload,
)
from PIL import Image

from .const import DOMAIN
from .renderer import oriented_preset, prefetch_history

POLICY = replace(DEFAULT_POLICY, user_agent="HomeAssistant-ble_esl")
"""The untrusted-payload limits: imagespec's e-paper defaults, and the old user agent."""

_SANDBOX: HassKey[Sandbox] = HassKey(f"{DOMAIN}_untrusted_sandbox")
_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_untrusted_render")


def font_dirs(hass: HomeAssistant) -> list[str]:
    """Where fonts are looked up by file name: the integration's, then /config/www/fonts."""
    return [str(Path(__file__).with_name("fonts")), hass.config.path("www/fonts")]


def get_sandbox(hass: HomeAssistant) -> Sandbox:
    """The one sandbox of this Home Assistant instance (created on first use)."""
    if (sandbox := hass.data.get(_SANDBOX)) is None:
        sandbox = hass.data[_SANDBOX] = Sandbox(policy=POLICY, font_dirs=font_dirs(hass))
    return sandbox


async def render_untrusted(
    hass: HomeAssistant,
    preset: Any,
    payload: list[dict[str, Any]],
    *,
    rotate: int = 0,
    background: str = "white",
) -> Image.Image:
    """Render an LLM-written payload for the preset in the sandbox (one at a time)."""
    canvas = oriented_preset(preset, int(rotate))
    try:
        # The cheap static checks first, so a refused payload never reads the recorder.
        validate_untrusted_payload(payload, False, (canvas.width, canvas.height), POLICY)
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    # The history is read under the same lock as the render, as before the sandbox
    # moved to imagespec: concurrent requests never hold several windows of history.
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        history = await prefetch_history(hass, payload)
        try:
            return await get_sandbox(hass).render(
                payload,
                preset.width,
                preset.height,
                palette=PALETTES.get(getattr(preset, "colors", "BWRY"), PALETTES["BWRY"]),
                rotate=int(rotate),
                background=background,
                history=history,
            )
        except RenderError as err:  # SandboxError included
            raise HomeAssistantError(str(err)) from err
