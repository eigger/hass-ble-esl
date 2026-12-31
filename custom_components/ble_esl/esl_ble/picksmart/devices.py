"""PickSmart model catalog; the advertisement names the model (device id) and firmware."""

from __future__ import annotations

import dataclasses

from ..base import DevicePreset
from .image import ENCODINGS


def _preset(
    device_id: int,
    name: str,
    width: int,
    height: int,
    colors: str,
    *,
    rotation: int = 0,
    mirror_x: bool = False,
    mirror_y: bool = False,
    encoding: str | None = None,
    interleave: bool = False,
    black_plane: bool = False,
    size_mode: int = 0,
    stream: bool = False,
) -> DevicePreset:
    encoding = encoding or ("2bpp" if colors == "BWRY" else "planes")
    if encoding not in ENCODINGS:
        raise ValueError(f"{name}: unknown encoding {encoding}")
    extra: dict[str, int | bool | str] = {
        "rotation": rotation,
        "mirror_x": mirror_x,
        "mirror_y": mirror_y,
        "encoding": encoding,
    }
    if interleave:
        extra["interleave"] = True
    if black_plane:
        extra["black_plane"] = True
    if size_mode:
        extra["size_mode"] = size_mode
    if stream:
        extra["stream"] = True
    key = f"0x{device_id:04X}"
    return DevicePreset(
        key=key,
        display_name=name,
        width=width,
        height=height,
        colors=colors,
        extra=extra,
    )


PRESETS: dict[str, DevicePreset] = {
    preset.key: preset
    for preset in (
        _preset(0x00A0, '2.1" TFT BW', 250, 132, "BW", rotation=90, mirror_x=True, interleave=True),
        _preset(0x000B, '2.1" EPD BWR', 212, 104, "BWR", rotation=270, mirror_x=True),
        _preset(0x010B, '2.1" EPD BWR', 250, 128, "BWR", rotation=270, mirror_x=True),
        _preset(0x010E, '2.1" EPD BWRY', 250, 128, "BWRY", rotation=90),
        # Hardware 0x410B with firmware 0x81xx: BleTag sets byte 5 of SIZE to 0x01
        # when bit 0x80 of the firmware's high byte is set, then streams every part after
        # the first request without waiting for the next one. Same image as 0x010B.
        _preset(
            0x410B,
            '2.1" EPD BWR (fw 0x81)',
            250,
            128,
            "BWR",
            rotation=90,
            encoding="2bpp",
            size_mode=0x01,
            stream=True,
        ),
        _preset(0x0028, '2.9" EPD BW', 296, 128, "BW", rotation=90),
        _preset(0x0033, '2.9" EPD BWR', 296, 128, "BWR", rotation=90),
        _preset(0x002E, '2.9" EPD BWRY', 296, 128, "BWRY", rotation=90),
        _preset(
            0x022B,
            '3.7" EPD BWR',
            240,
            416,
            "BWR",
            rotation=180,
            mirror_x=True,
            encoding="lines",
        ),
        _preset(0x004B, '4.2" EPD BWR', 400, 300, "BWR"),
        _preset(0x004E, '4.2" EPD BWRY', 400, 300, "BWRY"),
        _preset(
            0x012B,
            '7.5" EPD BWR',
            800,
            480,
            "BWR",
            mirror_y=True,
            encoding="quicklz",
            black_plane=True,
        ),
        _preset(0x008B, '10.2" EPD BWR', 960, 640, "BWR", encoding="quicklz"),
    )
}

_SCAN_KEYS = ("rotation", "mirror_x", "mirror_y", "encoding", "interleave")


def same_scan(a: DevicePreset, b: DevicePreset) -> bool:
    """Whether two presets turn a picture into the same pixels on the wire."""
    return (a.width, a.height) == (b.width, b.height) and all(
        a.extra.get(key) == b.extra.get(key) for key in _SCAN_KEYS
    )


# (device id, firmware) -> the encoding that firmware expects instead.
FIRMWARE_ENCODINGS = {(0x012B, 0x8101): "lines"}


def preset_for_device(
    device_id: int, firmware: int, hardware: int | None = None
) -> DevicePreset | None:
    """The catalog preset for `hardware` (full id) or else `device_id`, with the
    encoding its `firmware` needs."""
    preset = PRESETS.get(f"0x{hardware:04X}") if hardware is not None else None
    preset = preset or PRESETS.get(f"0x{device_id:04X}")
    if preset is None:
        return None
    encoding = FIRMWARE_ENCODINGS.get((device_id, firmware))
    if encoding is None:
        return preset
    return dataclasses.replace(preset, extra={**preset.extra, "encoding": encoding})
