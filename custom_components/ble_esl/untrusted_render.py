"""Render a payload a language model wrote, in a resource-limited child process.

Static checks (payload_limits) catch what can be predicted; this is the hard
boundary for what cannot. The child (untrusted_worker.py) caps its memory and
CPU, the parent caps wall-clock time and output size and kills it on overrun.
Renders run one at a time, dry runs included.
"""

from __future__ import annotations

import asyncio
from io import BytesIO
import logging
import os
from pathlib import Path
import sys
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey
from PIL import Image

from .const import DOMAIN
from .payload_limits import validate_untrusted_payload
from .renderer import oriented_preset, prefetch_history

_LOGGER = logging.getLogger(__name__)

WORKER = Path(__file__).with_name("untrusted_worker.py")
RENDER_TIMEOUT_S = 20.0
"""Wall-clock limit for one render (the child also has a 15 s CPU limit)."""
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
_MAX_STDERR = 4096
_PASS_ENV = ("PATH", "LANG", "LC_ALL", "TMPDIR", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR")

_LOCK: HassKey[asyncio.Semaphore] = HassKey(f"{DOMAIN}_untrusted_render")


def _environment() -> dict[str, str]:
    """A small environment: the paths the child imports from, nothing secret."""
    env = {key: os.environ[key] for key in _PASS_ENV if key in os.environ}
    # Dependencies may live in HA's virtual environment or /config/deps.
    # Fewer threads and allocator arenas mean less address space for the memory limit to count.
    env.update(
        OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", MALLOC_ARENA_MAX="2"
    )
    env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
    return env


async def _read(
    process: asyncio.subprocess.Process, stream: asyncio.StreamReader, cap: int, *, truncate: bool
) -> bytes:
    """Everything the child writes; past `cap` it is an error, or cut off for `truncate`."""
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) + len(chunk) > cap:
            if not truncate:
                process.kill()
                raise HomeAssistantError("The render produced too much output.")
            data += chunk[: cap - len(data)]
            continue
        data += chunk
    return bytes(data)


async def run_worker(job: dict[str, Any], timeout: float = RENDER_TIMEOUT_S) -> bytes:
    """Run the worker on a job; PNG bytes, or HomeAssistantError saying why not."""
    import json

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-P",  # the script's directory has a types.py that must not shadow the standard one
        str(WORKER),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_environment(),
    )
    assert process.stdin and process.stdout and process.stderr

    async def converse() -> tuple[bytes, bytes]:
        process.stdin.write(json.dumps(job).encode())  # type: ignore[union-attr]
        try:
            await process.stdin.drain()  # type: ignore[union-attr]
            process.stdin.close()  # type: ignore[union-attr]
        except (BrokenPipeError, ConnectionResetError):
            pass  # the child already exited; its status says why
        out, err, _ = await asyncio.gather(
            _read(process, process.stdout, MAX_OUTPUT_BYTES, truncate=False),  # type: ignore[arg-type]
            _read(process, process.stderr, _MAX_STDERR, truncate=True),  # type: ignore[arg-type]
            process.wait(),
        )
        return out, err

    try:
        out, err = await asyncio.wait_for(converse(), timeout)
    except TimeoutError:
        raise HomeAssistantError(f"The render took longer than {timeout:g} seconds.") from None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()

    code = process.returncode
    message = err.decode(errors="replace").strip()
    if code == 0:
        return out
    if code == 2 and message.startswith("ERROR: "):
        raise HomeAssistantError(message[len("ERROR: ") :])
    if code == 3:
        raise HomeAssistantError("The render ran out of memory.")
    if code is not None and code < 0:
        raise HomeAssistantError("The render used too much time or memory and was stopped.")
    _LOGGER.warning("Untrusted render worker exited with %s: %s", code, message)
    raise HomeAssistantError("The render failed.")


async def render_untrusted(
    hass: HomeAssistant,
    preset: Any,
    payload: list[dict[str, Any]],
    *,
    rotate: int = 0,
    background: str = "white",
) -> Image.Image:
    """Render an LLM-written payload for the preset in the worker (one at a time)."""
    canvas = oriented_preset(preset, int(rotate))
    try:
        # The cheap static checks again (decoding inline images is the worker's job).
        validate_untrusted_payload(payload, False, (canvas.width, canvas.height))
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    try:
        import certifi

        cafile: str | None = certifi.where()
    except ImportError:
        cafile = None

    async with hass.data.setdefault(_LOCK, asyncio.Semaphore(1)):
        job = {
            "payload": payload,
            "width": preset.width,
            "height": preset.height,
            "colors": getattr(preset, "colors", "BWRY"),
            "rotate": int(rotate),
            "background": background,
            "font_dirs": [
                str(Path(__file__).with_name("fonts")),
                hass.config.path("www/fonts"),
            ],
            "history": await prefetch_history(hass, payload),
            "cafile": cafile,
        }
        png = await run_worker(job)

    def decode() -> Image.Image:
        with Image.open(BytesIO(png)) as image:
            return image.convert("RGB")

    return await hass.async_add_executor_job(decode)
