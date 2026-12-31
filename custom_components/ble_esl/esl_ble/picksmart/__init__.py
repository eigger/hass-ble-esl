"""PickSmart protocol implementation (tags sold as Gicisky)."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from blesession import SessionTrace, ble_session

from ..base import (
    CONNECT_ATTEMPTS,
    AdvertisementInfo,
    Capabilities,
    DevicePreset,
    EslProtocol,
    FeatureUnsupported,
    LedFlash,
)
from . import writer
from .const import MANUFACTURER_ID
from .devices import PRESETS, preset_for_device, same_scan
from .parser import PickSmartBluetoothDeviceData, is_picksmart_advertisement
from .wire import parse_advertisement

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.device import BLEDevice
    from home_assistant_bluetooth import BluetoothServiceInfoBleak


class PickSmartProtocol(EslProtocol):
    """PickSmart ESL protocol."""

    id = "picksmart"
    label = "PickSmart"
    name = "PickSmart (gicisky)"
    capabilities = Capabilities(
        passive_battery=True,
        session_battery=False,
        session_temperature=False,
        palettes=("BW", "BWR", "BWRY"),
        led=True,
    )
    PRESETS = PRESETS
    parser_cls = PickSmartBluetoothDeviceData
    prepare_image = staticmethod(writer.prepare)
    write_session = staticmethod(writer.write_session)

    def has_led(self, preset: DevicePreset) -> bool:
        """Only the BWRY models: the LED command (0x22) was found on a 2.9" BWRY.

        A 2.1" BWR (hw 0x410B, firmware 0x8101) connects but never answers it,
        and the vendor app (BleTag 3.0.57) has no LED command to go by.
        """
        return preset.colors == "BWRY"

    async def after_write(
        self,
        client: BleakClient,
        address: str,
        preset: DevicePreset,
        *,
        led: LedFlash,
        trace: SessionTrace,
    ) -> None:
        """Flash the LED over the write's link, the way flash_led() does."""
        await writer.flash_led(
            client, address, led.rgb, led.interval_ms, led.duration_s, trace=trace
        )

    async def flash_led(
        self,
        ble_device: BLEDevice,
        preset: DevicePreset,
        *,
        rgb: tuple[int, int, int],
        interval_ms: int,
        duration_s: int,
        trace: SessionTrace | None = None,
    ) -> None:
        """Connect and flash the LED."""
        if not self.has_led(preset):
            raise FeatureUnsupported(f"{self.label} {preset.display_name} tags have no LED")
        trace = trace if trace is not None else self.new_trace()
        async with ble_session(ble_device, trace=trace, max_attempts=CONNECT_ATTEMPTS) as client:
            await writer.flash_led(
                client, ble_device.address, rgb, interval_ms, duration_s, trace=trace
            )

    def refine_preset(self, preset: DevicePreset, info: AdvertisementInfo | None) -> DevicePreset:
        """The advertised model and firmware are authoritative.

        Except over a streaming preset chosen by hand (the fw 0x81 2.1" BWR,
        0x410B): a tag advertising hardware 0x410E / firmware 0x8101 is also
        detected as the 2.1" BWRY (0x010E), which draws the same picture but
        without the SIZE mode and streaming that tag needs. So a hand-picked
        streaming preset stays as long as the detected one scans the same.
        """
        if info is None or not info.raw:
            return preset
        refined = (
            preset_for_device(info.raw["device_id"], info.raw["firmware"], info.raw.get("hardware"))
            or preset
        )
        if preset.extra.get("stream") and same_scan(preset, refined):
            return preset
        return refined

    def parse_advertisement(
        self, service_info: BluetoothServiceInfoBleak
    ) -> AdvertisementInfo | None:
        """Battery, versions and, for a catalog model, its key."""
        advertisement = parse_advertisement(service_info.manufacturer_data.get(MANUFACTURER_ID))
        if advertisement is None:
            return None
        hardware_key = f"0x{advertisement.hardware:04X}"
        model_key = hardware_key if hardware_key in PRESETS else advertisement.model_key
        return AdvertisementInfo(
            battery_mv=advertisement.battery_mv,
            model_key=model_key if model_key in PRESETS else None,
            sw_version=f"0x{advertisement.firmware:04X}",
            hw_version=f"0x{advertisement.hardware:04X}",
            raw=dataclasses.asdict(advertisement),
        )


__all__ = [
    "PRESETS",
    "PickSmartBluetoothDeviceData",
    "PickSmartProtocol",
    "is_picksmart_advertisement",
    "preset_for_device",
]
