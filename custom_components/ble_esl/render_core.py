"""Rendering that needs neither Home Assistant nor the integration package.

The trusted renderer (renderer.py) and the untrusted worker process
(untrusted_worker.py) share this, so both draw the same pixels. The worker
loads this module without importing the integration, so nothing here may
import Home Assistant or anything but `safe_images` from the package.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterable, Mapping, Sequence
from io import BytesIO
import os
from typing import Any

from imagespec import RenderContext, render
from imagespec.dispatch import render_element
from imagespec.state import RenderState
from PIL import Image

from .safe_images import MAX_UNTRUSTED_IMAGE_BYTES, fetch_public_image

PALETTES: dict[str, list[str]] = {
    "BW": ["black", "white"],
    "BWR": ["black", "white", "red"],
    "BWRY": ["black", "white", "red", "yellow"],
}
DEFAULT_FONT = "NotoSansKR-Regular.ttf"


def encode_png(image: Image.Image) -> bytes:
    """PNG-encode a rendered image (CPU-bound; run in an executor)."""
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def make_font_resolver(font_dirs: Iterable[str]) -> Callable[[str], str | None]:
    """Fonts by file name from these directories, in order (never a path from a payload)."""
    dirs = list(font_dirs)

    def font_resolver(name: str) -> str | None:
        base_name = os.path.basename(name)
        for directory in dirs:
            path = os.path.join(directory, base_name)
            if os.path.exists(path):
                return path
        return None

    return font_resolver


def prepare_elements(payload: Sequence[dict], context: RenderContext) -> list[dict]:
    """Lower free-angle groups to portable imagespec images in the render worker.

    imagespec 1.1 accepts numeric group angles but only draws quarter turns.
    Rasterizing just these groups keeps alpha/layer order and leaves the source
    components and their live bindings intact in the designer document.
    """
    prepared = []
    for element in payload:
        item = dict(element)
        if "elements" in item:
            item["elements"] = prepare_elements(item["elements"], context)
        angle = float(item.get("rotate", 0) or 0)
        if item.get("type") == "group" and angle % 90:
            width, height = round(item["width"]), round(item["height"])
            state = RenderState(Image.new("RGBA", (width, height)), width, height, context)
            render_element(state, {**item, "x": 0, "y": 0, "rotate": 0})
            tile = state.img.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
            item = {
                "type": "dlimg",
                "x": item.get("x", 0),
                "y": item.get("y", 0),
                "xsize": tile.width,
                "ysize": tile.height,
                "url": "data:image/png;base64," + base64.b64encode(encode_png(tile)).decode(),
                "dither": item.get("dither", False),
            }
        prepared.append(item)
    return prepared


class Sample(dict):
    """One history sample, readable as a dict and as a State (imagespec 1.1 reads the first
    sample of a series by attribute, later releases by key)."""

    @property
    def state(self) -> str:
        return self["state"]

    @property
    def last_changed(self) -> str:
        return self["last_changed"]


def untrusted_context(
    *,
    font_dirs: Iterable[str],
    palette: Any,
    history: Mapping[str, list[dict[str, str]]],
    default_font: str = DEFAULT_FONT,
) -> RenderContext:
    """A context for a payload a language model wrote.

    No local images, a small download cap, only public https hosts, and
    history only from what the host fetched beforehand.
    """

    def history_provider(entity_ids: Sequence[str], start: Any, end: Any) -> dict[str, Any]:
        return {
            entity: [Sample(row) for row in history[entity]]
            for entity in entity_ids
            if entity in history
        }

    return RenderContext(
        font_resolver=make_font_resolver(font_dirs),
        history_provider=history_provider,
        default_font=default_font,
        palette=palette,
        allow_local_images=False,
        max_image_bytes=MAX_UNTRUSTED_IMAGE_BYTES,
        image_fetcher=fetch_public_image,
    )


def render_untrusted_job(job: Mapping[str, Any]) -> bytes:
    """Render a job (see untrusted_render.py) to PNG bytes; RenderError on refusal."""
    colors = str(job.get("colors", "BWRY"))
    context = untrusted_context(
        font_dirs=job["font_dirs"],
        palette=PALETTES.get(colors, PALETTES["BWRY"]),
        history=job.get("history") or {},
    )
    payload = prepare_elements(job["payload"], context)
    image = render(
        payload=payload,
        width=int(job["width"]),
        height=int(job["height"]),
        rotate=int(job.get("rotate", 0)),
        rotate_mode="canvas",  # ESL panel: fixed resolution, background rotates
        background=job.get("background", "white"),
        dither=False,
        context=context,
    )
    return encode_png(image)
