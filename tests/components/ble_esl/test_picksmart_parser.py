"""Tests for PickSmart advertisement parser and broadcast decoding."""

from __future__ import annotations

from unittest.mock import MagicMock

from custom_components.ble_esl.esl_ble.picksmart.const import (
    MANUFACTURER_ID,
    SERVICE_UUIDS,
)
from custom_components.ble_esl.esl_ble.picksmart.devices import (
    PRESETS,
    preset_for_device,
)
from custom_components.ble_esl.esl_ble.picksmart.parser import (
    PickSmartBluetoothDeviceData,
    is_picksmart_advertisement,
)
from custom_components.ble_esl.esl_ble.picksmart.wire import parse_advertisement
from tests.components.ble_esl.bt import binary_values, sensor_values, service_info, update_device


def test_picksmart_parser_supported():
    """Verify PickSmart advertisement matcher."""
    parser = PickSmartBluetoothDeviceData(PRESETS["0x0033"])

    # Match by Manufacturer ID 0x5053 (20563)
    info_mfr = MagicMock()
    info_mfr.manufacturer_data = {MANUFACTURER_ID: b"\x00" * 5}
    info_mfr.service_uuids = []
    assert is_picksmart_advertisement(info_mfr) is True
    assert parser.supported(info_mfr) is True

    # Match by Service UUID
    info_uuid = MagicMock()
    info_uuid.manufacturer_data = {}
    info_uuid.service_uuids = [SERVICE_UUIDS[0]]
    assert is_picksmart_advertisement(info_uuid) is True
    assert parser.supported(info_uuid) is True

    # Non-matching advertisement
    info_other = MagicMock()
    info_other.manufacturer_data = {48042: b"\x00"}
    info_other.service_uuids = ["00001523-1212-efde-1523-785feabcd123"]
    assert is_picksmart_advertisement(info_other) is False
    assert parser.supported(info_other) is False


def test_picksmart_rejects_shared_manufacturer_id():
    """An E0FF device sharing the company ID is not a PickSmart tag."""
    info = service_info(
        "5C:17:AA:71:12:57",
        manufacturer_data={MANUFACTURER_ID: bytes.fromhex("0d105c17aa711257")},
        service_uuids=["0000e0ff-0000-1000-8000-00805f9b34fb"],
    )
    assert is_picksmart_advertisement(info) is False
    assert PickSmartBluetoothDeviceData(PRESETS["0x0033"]).supported(info) is False


def test_picksmart_parse_advertisement():
    """2.9" BWR: hardware 0x4033 (device id 0x0033), 3.0 V, firmware 0x8101."""
    advertisement = parse_advertisement(bytes([0x33, 0x1E, 0x81, 0x01, 0x40]))
    assert advertisement is not None
    assert advertisement.device_id == 0x0033
    assert advertisement.model_key == "0x0033"
    assert advertisement.battery_mv == 3000
    assert advertisement.firmware == 0x8101
    assert advertisement.hardware == 0x4033
    assert parse_advertisement(bytes(4)) is None
    assert parse_advertisement(None) is None


def test_picksmart_parser_device_info_and_battery():
    """Verify parser extracts battery percentage, voltage, and device info."""
    parser = PickSmartBluetoothDeviceData(PRESETS["0x0033"])
    info = service_info(
        "AA:BB:CC:DD:EE:FF",
        service_uuids=[SERVICE_UUIDS[0]],
        manufacturer_data={MANUFACTURER_ID: bytes([0x33, 0x1A, 0x81, 0x01, 0x40])},  # 2.6V
    )

    update = parser.update(info)

    assert update.title == 'CCDDEEFF (2.9" EPD BWR)'
    device = update_device(update)
    assert device.name == "Gicisky CCDDEEFF"
    assert device.sw_version == "0x8101"
    values = sensor_values(update)
    assert values["voltage"] == 2.6
    # (2.6 - 2.5) * 100 / (2.9 - 2.5) = 25%
    assert values["battery"] == 25
    assert binary_values(update)["battery"] is False


def test_picksmart_parser_battery_low_and_clamp():
    """Battery low turns on at 2.5 V; percentage clamps to 0-100."""

    def run(decivolts):
        parser = PickSmartBluetoothDeviceData(PRESETS["0x0033"])
        update = parser.update(
            service_info(
                "AA:BB:CC:DD:EE:FF",
                service_uuids=[SERVICE_UUIDS[0]],
                manufacturer_data={MANUFACTURER_ID: bytes([0x33, decivolts, 0x81, 0x01, 0x40])},
            )
        )
        return sensor_values(update)["battery"], binary_values(update)["battery"]

    assert run(0x18) == (0, True)  # 2.4 V
    assert run(0x19) == (0, True)  # 2.5 V
    assert run(0x1A) == (25, False)  # 2.6 V
    assert run(0x1D) == (100, False)  # 2.9 V
    assert run(0x20) == (100, False)  # 3.2 V (clamped)


def test_picksmart_firmware_encoding():
    """7.5\" BWR: QuickLZ, except firmware 0x8101, which takes headed lines."""
    assert preset_for_device(0x012B, 0x0101).extra["encoding"] == "quicklz"
    assert preset_for_device(0x012B, 0x8101).extra["encoding"] == "lines"
    assert preset_for_device(0x0999, 0x0101) is None


def test_picksmart_protocol_refine_preset():
    """Verify PickSmartProtocol.refine_preset adjusts preset using AdvertisementInfo."""
    from custom_components.ble_esl.esl_ble.base import AdvertisementInfo
    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol

    protocol = PickSmartProtocol()
    preset_75 = protocol.presets()["0x012B"]

    # 1. Without AdvertisementInfo -> unmodified
    assert protocol.refine_preset(preset_75, None) == preset_75

    # 2. With normal firmware 0x0101 -> QuickLZ
    info_normal = AdvertisementInfo(raw={"device_id": 0x012B, "firmware": 0x0101})
    assert protocol.refine_preset(preset_75, info_normal).extra["encoding"] == "quicklz"

    # 3. With firmware 0x8101 on 7.5" -> headed lines
    info_quirk = AdvertisementInfo(raw={"device_id": 0x012B, "firmware": 0x8101})
    assert protocol.refine_preset(preset_75, info_quirk).extra["encoding"] == "lines"

    # 4. Advertisement is authoritative for PickSmart: if advertisement reports 0x012B, it resolves to 0x012B
    preset_29 = protocol.presets()["0x0033"]
    refined_adv_authority = protocol.refine_preset(preset_29, info_quirk)
    assert refined_adv_authority.key == "0x012B"
    assert refined_adv_authority.width == 800


def test_picksmart_21_bwry_is_recognised():
    """Hardware 0x410E, firmware 0x8101 is the 2.1" BWRY (#398)."""
    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol

    protocol = PickSmartProtocol()
    info = protocol.parse_advertisement(
        service_info(
            "AA:BB:CC:DD:EE:FF",
            manufacturer_data={MANUFACTURER_ID: bytes([0x0E, 0x1E, 0x81, 0x01, 0x41])},
        )
    )
    assert info.model_key == "0x010E"
    assert (info.hw_version, info.sw_version) == ("0x410E", "0x8101")
    # A tag set up by hand as the 2.1" BWR moves to its own model.
    assert protocol.refine_preset(PRESETS["0x010B"], info) is PRESETS["0x010E"]


def test_picksmart_21_fw81_streaming_preset_kept_when_chosen_by_hand():
    """A 2.1" set up by hand as 0x410B keeps it over the detected 0x010E.

    Both scan the same, but only 0x410B sends the SIZE mode byte and streams,
    which a 2.1" BWR advertising hardware 0x410E / firmware 0x8101 needs.
    """
    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol

    protocol = PickSmartProtocol()
    info = protocol.parse_advertisement(
        service_info(
            "AA:BB:CC:DD:EE:FF",
            manufacturer_data={MANUFACTURER_ID: bytes([0x0E, 0x1E, 0x81, 0x01, 0x41])},
        )
    )
    chosen = PRESETS["0x410B"]
    assert chosen.extra["stream"] is True
    assert chosen.extra["size_mode"] == 0x01
    assert protocol.refine_preset(chosen, info) is chosen
    # Detection is unchanged for every other starting point (#398).
    assert protocol.refine_preset(PRESETS["0x010B"], info) is PRESETS["0x010E"]


def test_picksmart_streaming_preset_yields_to_a_different_scan():
    """A hand-picked streaming preset does not survive a tag that scans differently."""
    from custom_components.ble_esl.esl_ble.base import AdvertisementInfo
    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol
    from custom_components.ble_esl.esl_ble.picksmart.devices import same_scan

    protocol = PickSmartProtocol()
    info = AdvertisementInfo(raw={"device_id": 0x0033, "firmware": 0x0001})
    assert not same_scan(PRESETS["0x410B"], PRESETS["0x0033"])
    assert protocol.refine_preset(PRESETS["0x410B"], info) is PRESETS["0x0033"]
    assert same_scan(PRESETS["0x410B"], PRESETS["0x010E"])
