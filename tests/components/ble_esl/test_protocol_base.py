"""Tests for the shared BleParser / EslProtocol behaviour in esl_ble/base.py."""

from __future__ import annotations

import asyncio

from blesession import session as session_mod
from blesession.testing import FakeClient, FakeDevice, fake_connect
import pytest

from custom_components.ble_esl import esl_ble
from custom_components.ble_esl.esl_ble.base import (
    CONNECT_ATTEMPTS,
    STAGE_HANDSHAKE,
    STAGE_MAP,
    STAGE_TRANSFER,
    BleParser,
    Capabilities,
    DevicePreset,
    EslProtocol,
    ProtocolContractError,
    WriteResult,
    battery_percent,
)
from tests.components.ble_esl.bt import service_info, update_device

PRESET = DevicePreset(key="p", display_name='Panel 2.9"', width=296, height=128)
PRESET_WITH_RES = DevicePreset(key="q", display_name="Panel 296x128", width=296, height=128)


@pytest.mark.parametrize(
    ("volts", "expected"),
    [(3.0, 100), (2.6, 50), (2.2, 0), (3.4, 100), (1.9, 0), (2.61, 51)],
)
def test_battery_percent_linear_clamped(volts, expected):
    assert battery_percent(volts, 2.2, 3.0) == expected


class _Parser(BleParser):
    brand = "Acme"
    fallback_name = "Generic"
    is_advertisement = staticmethod(lambda info: info.name == "yes")


def _info(name="yes", address="66:66:54:20:00:55"):
    return service_info(address, name=name)


def test_parser_naming_with_and_without_preset():
    parser = _Parser()
    update = parser.update(_info())
    assert update.title == "54200055 (Generic)"
    device = update_device(update)
    assert device.name == "Acme 54200055"
    assert device.model == "Generic"
    assert device.manufacturer == "Acme"

    parser.set_preset(PRESET)  # re-derives naming from the last advertisement
    update = parser.update(_info())
    assert update.title == '54200055 (Panel 2.9")'
    assert update_device(update).model == 'Panel 2.9" 296x128'

    parser.set_preset(PRESET_WITH_RES)  # resolution already in the name: not repeated
    assert update_device(parser.update(_info())).model == "Panel 296x128"


def test_parser_ignores_foreign_advertisements():
    parser = _Parser(PRESET)
    update = parser.update(_info(name="no"))
    assert parser.last_service_info is None
    assert update.title is None and update.devices == {}


class _Protocol(EslProtocol):
    id = "t"
    label = "T"
    name = "Test"
    capabilities = Capabilities(False, False, False, ("BWRY",))
    PRESETS = {PRESET.key: PRESET}
    parser_cls = _Parser

    def parse_advertisement(self, service_info):
        return None

    def prepare_image(self, preset, image, address):
        return image

    async def write_session(self, client, address, preset, prepared, **kwargs):
        return WriteResult(success=True)


def test_flash_led_is_unsupported_by_default():
    from custom_components.ble_esl.esl_ble.base import FeatureUnsupported

    protocol = _Protocol()
    assert protocol.capabilities.led is False
    with pytest.raises(FeatureUnsupported, match="T tags cannot flash an LED") as info:
        asyncio.run(
            protocol.flash_led(None, PRESET, rgb=(255, 255, 255), interval_ms=500, duration_s=10)
        )
    assert info.value.retryable is False


def test_picksmart_declares_led_support():
    assert esl_ble.get("picksmart").capabilities.led is True
    assert not [p.id for p in esl_ble.all_protocols() if p.id != "picksmart" and p.capabilities.led]


def test_protocol_declarative_defaults():
    protocol = _Protocol()
    assert protocol.presets() is _Protocol.PRESETS
    assert protocol.brand == "Acme"  # from the parser class
    assert isinstance(protocol.create_parser(PRESET), _Parser)
    assert protocol.supported(_info()) and not protocol.supported(_info(name="no"))


def _define(**attrs):
    """Define a protocol subclass with the given class body; returns the error message or None."""
    body = dict(
        id="x",
        label="X",
        name="X",
        capabilities=_Protocol.capabilities,
        PRESETS=_Protocol.PRESETS,
        parser_cls=_Parser,
        parse_advertisement=lambda self, i: None,
        prepare_image=lambda self, p, i, a: i,
        write_session=_Protocol.write_session,
    )
    body.update(attrs)
    for key, value in list(body.items()):
        if value is _REMOVE:
            del body[key]
    try:
        type("Probe", (EslProtocol,), body)
    except ProtocolContractError as err:
        return str(err)
    return None


_REMOVE = object()


def test_contract_complete_protocol_defines_cleanly():
    assert _define() is None


def test_contract_reports_every_missing_piece_at_definition_time():
    message = _define(label=_REMOVE, PRESETS={}, parse_advertisement=_REMOVE)
    assert "class attribute 'label'" in message
    assert "PRESETS is empty" in message
    assert "parse_advertisement() not implemented" in message


def test_contract_write_path_requires_hooks_or_write_image():
    assert "write path" in _define(prepare_image=_REMOVE)
    assert "write path" in _define(write_session=_REMOVE)

    async def write_image(self, *args, **kwargs):
        return WriteResult(success=True)

    assert _define(prepare_image=_REMOVE, write_session=_REMOVE, write_image=write_image) is None


def test_contract_validates_presets_against_class_attributes():
    bad_key = {"other": PRESET}
    assert "PRESETS['other'].key is 'p'" in _define(PRESETS=bad_key)
    bw_only = Capabilities(False, False, False, ("BW",))
    assert "not in capabilities.palettes" in _define(capabilities=bw_only)
    assert "parser_cls must be a BleParser subclass" in _define(parser_cls=object)


def test_contract_parser_requires_brand_name_and_matcher():
    with pytest.raises(ProtocolContractError, match="fallback_name"):
        type("P", (BleParser,), {"brand": "b", "is_advertisement": staticmethod(lambda i: True)})
    with pytest.raises(ProtocolContractError, match="is_advertisement not provided"):
        type("P", (BleParser,), {"brand": "b", "fallback_name": "n"})


def test_contract_rejects_empty_identity_strings():
    message = _define(id="", label="")
    assert "class attribute 'id' is empty" in message
    assert "class attribute 'label' is empty" in message


def test_registry_rejects_duplicate_ids(monkeypatch):
    monkeypatch.setattr(esl_ble, "_PROTOCOLS", dict(esl_ble._PROTOCOLS))
    esl_ble.register(_Protocol())
    with pytest.raises(ProtocolContractError, match="already registered"):
        esl_ble.register(type("Dup", (_Protocol,), {})())


def test_preset_for_falls_back_to_first_preset():
    protocol = _Protocol()
    assert protocol.preset_for("p") is PRESET
    assert protocol.preset_for("290") is PRESET  # foreign/stale key
    assert protocol.preset_for(None) is PRESET


# ── Write path ───────────────────────────────────────────────────────────
#
# The session skeleton (connect / disconnect / notifications / the attempt
# bound) is blesession's and tested there; these cover what base.py adds:
# the trace it hands the writer and how a failure comes back.


def _prepared():
    prepared = asyncio.get_running_loop().create_future()
    prepared.set_result(b"x")
    return prepared


def _connected(monkeypatch, client=None):
    client = client or FakeClient()
    monkeypatch.setattr(session_mod, "establish_connection", fake_connect(client))
    return client


def test_write_prepared_propagates_session_errors_and_disconnects(monkeypatch):
    """Errors raised inside write_session propagate with the stage on the
    trace; the link is closed either way; the caller-owned encode future is
    untouched."""

    class Protocol(_Protocol):
        id = "t2"

        async def write_session(self, client, address, preset, prepared, *, trace, **kwargs):
            assert address == "AA:BB:CC:DD:EE:FF"
            await prepared
            raise TimeoutError()

    async def _test():
        client = _connected(monkeypatch)
        prepared = _prepared()
        trace = Protocol().new_trace()

        with pytest.raises(TimeoutError):
            await Protocol().write_prepared(FakeDevice(), PRESET, prepared, trace=trace)

        # Before any protocol stage: the session itself is where it died.
        assert trace.failed_primary == "session"
        assert set(trace.timings) == {"connect", "session", "disconnect"}
        assert client.disconnects == 1
        assert prepared.done() and not prepared.cancelled()

    asyncio.run(_test())


def test_write_prepared_times_connect_and_session_around_the_writer(monkeypatch):
    class Protocol(_Protocol):
        id = "t3"

        async def write_session(self, client, address, preset, prepared, *, trace, **kwargs):
            await prepared
            with trace.timed(STAGE_HANDSHAKE):
                pass
            with trace.timed(STAGE_TRANSFER):
                pass
            return WriteResult(success=True)

    async def _test():
        _connected(monkeypatch)
        trace = Protocol().new_trace()
        result = await Protocol().write_prepared(FakeDevice(), PRESET, _prepared(), trace=trace)
        assert result.success
        assert list(trace.timings) == ["connect", "handshake", "transfer", "session", "disconnect"]
        assert trace.failed_stage is None

    asyncio.run(_test())


def test_write_prepared_caps_the_connect_attempts(monkeypatch):
    """One write attempt must not hold the BLE lock for bleak_retry_connector's
    default four 20 s connects: the cap has to reach establish_connection."""
    seen = {}
    connect = fake_connect(FakeClient())

    async def spy(*args, **kwargs):
        seen.update(kwargs)
        return await connect(*args, **kwargs)

    monkeypatch.setattr(session_mod, "establish_connection", spy)

    class Protocol(_Protocol):
        id = "t4"

        async def write_session(self, client, address, preset, prepared, *, trace, **kwargs):
            return WriteResult(success=True)

    async def _test():
        await Protocol().write_prepared(FakeDevice(), PRESET, _prepared())

    asyncio.run(_test())
    assert seen["max_attempts"] == CONNECT_ATTEMPTS


def test_new_trace_maps_the_handshake_to_auth():
    trace = _Protocol().new_trace()
    with pytest.raises(ValueError), trace.timed(STAGE_HANDSHAKE):
        raise ValueError
    assert trace.failed_stage == "handshake"
    assert trace.failed_primary == "auth"
    assert trace.failed_detail == "handshake"


def test_write_prepared_records_the_link(monkeypatch):
    """Which radio the link took is on the trace for the integration to name."""

    class Protocol(_Protocol):
        id = "t4"

        async def write_session(self, client, address, preset, prepared, *, trace, **kwargs):
            await prepared
            return WriteResult(success=True)

    async def _test():
        client = FakeClient()
        client._connected_scanner = scanner = object()
        _connected(monkeypatch, client)
        trace = Protocol().new_trace()
        await Protocol().write_prepared(
            FakeDevice(details={"source": "AA:11"}), PRESET, _prepared(), trace=trace
        )
        assert trace.link is not None
        assert trace.link.via is scanner and trace.link.source == "AA:11"

    asyncio.run(_test())


def test_write_prepared_without_a_trace_makes_its_own(monkeypatch):
    class Protocol(_Protocol):
        id = "t5"

        async def write_session(self, client, address, preset, prepared, *, trace, **kwargs):
            await prepared
            assert trace.stage_map == STAGE_MAP
            return WriteResult(success=True)

    async def _test():
        _connected(monkeypatch)
        assert (await Protocol().write_prepared(FakeDevice(), PRESET, _prepared())).success

    asyncio.run(_test())
