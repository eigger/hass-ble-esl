"""Tests for the shared BleParser / EslProtocol behaviour in esl_ble/base.py."""

from __future__ import annotations

import asyncio

from blesession import DeviceError, session as session_mod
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


class _LedProtocol(_Protocol):
    id = "tled"
    label = "TL"
    capabilities = Capabilities(False, False, False, ("BWRY",), led=True)

    def __init__(self, *, fail_write=False, hook_error=None):
        self.events = []
        self.fail_write = fail_write
        self.hook_error = hook_error

    async def write_session(self, client, address, preset, prepared, **kwargs):
        self.events.append("write_session")
        if self.fail_write:
            kwargs["trace"].fail("transfer")
            raise DeviceError("write failed")
        return WriteResult(success=True)

    async def after_write(self, client, address, preset, *, led, trace):
        self.events.append(("after_write", client, led))
        if self.hook_error is not None:
            raise self.hook_error


def _fake_session(monkeypatch, sessions):
    import contextlib

    @contextlib.asynccontextmanager
    async def fake_session(ble_device, validate, **kwargs):
        sessions.append("open")
        try:
            yield "CLIENT"
        finally:
            sessions.append("close")

    monkeypatch.setattr("custom_components.ble_esl.esl_ble.base.validated_session", fake_session)


def _write(protocol, led):
    device = type("D", (), {"address": "AA:BB:CC:DD:EE:FF"})()
    trace = protocol.new_trace()
    result = asyncio.run(protocol.write_prepared(device, PRESET, None, trace=trace, led=led))
    return result, trace


def test_write_prepared_flashes_in_the_same_session_after_the_write(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    sessions = []
    _fake_session(monkeypatch, sessions)
    led = LedFlash((0, 255, 0), 500, 5)
    protocol = _LedProtocol()
    result, trace = _write(protocol, led)
    assert protocol.events == ["write_session", ("after_write", "CLIENT", led)]
    assert sessions == ["open", "close"]
    assert result.success and result.led == "flashed" and result.led_error is None
    assert trace.facts["led"] == "flashed" and "led_s" in trace.facts


def test_write_prepared_without_led_does_not_flash(monkeypatch):
    _fake_session(monkeypatch, [])
    protocol = _LedProtocol()
    result, _ = _write(protocol, None)
    assert protocol.events == ["write_session"] and result.led is None


def test_write_prepared_never_flashes_after_a_failed_write(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])
    protocol = _LedProtocol(fail_write=True)
    with pytest.raises(DeviceError, match="write failed"):
        _write(protocol, LedFlash((255, 255, 255), 500, 10))
    assert protocol.events == ["write_session"]


@pytest.mark.parametrize("error", [DeviceError("no echo"), TimeoutError(), OSError("link lost")])
def test_an_led_failure_does_not_fail_the_write(monkeypatch, error, caplog):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])
    protocol = _LedProtocol(hook_error=error)
    result, trace = _write(protocol, LedFlash((255, 255, 255), 500, 10))
    assert result.success and result.led == "failed"
    assert result.led_error == (str(error) or type(error).__name__)
    assert trace.facts["led"] == "failed" and "no echo" not in str(trace.facts)
    assert trace.failed_stage is None  # the write's own trace is not marked
    assert "the LED flash failed" in caplog.text


def test_a_protocol_without_an_led_is_unsupported_not_an_error(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])

    class Plain(_LedProtocol):
        id = "tplain"
        capabilities = Capabilities(False, False, False, ("BWRY",))

    protocol = Plain()
    result, _ = _write(protocol, LedFlash((255, 255, 255), 500, 10))
    assert result.led == "unsupported" and protocol.events == ["write_session"]


def test_a_hung_led_step_is_bounded_and_does_not_fail_the_write(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])
    monkeypatch.setattr("custom_components.ble_esl.esl_ble.base.LED_AFTER_WRITE_TIMEOUT_S", 0.05)

    class Hung(_LedProtocol):
        async def after_write(self, client, address, preset, *, led, trace):
            await asyncio.sleep(3600)

    result, trace = _write(Hung(), LedFlash((255, 255, 255), 500, 10))
    assert result.success and result.led == "failed"
    assert result.led_error == "TimeoutError" and trace.facts["led"] == "failed"


def test_cancelling_the_led_step_propagates(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])
    protocol = _LedProtocol(hook_error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        _write(protocol, LedFlash((255, 255, 255), 500, 10))


def test_led_capability_without_an_after_write_hook_is_unsupported(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])

    class Forgot(_LedProtocol):
        id = "tforgot"
        after_write = EslProtocol.after_write

    result, trace = _write(Forgot(), LedFlash((255, 255, 255), 500, 10))
    assert result.success and result.led == "unsupported" and result.led_error is None
    assert trace.facts["led"] == "unsupported"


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


def test_picksmart_flashes_only_the_bwry_models():
    """The LED command is known to work on the BWRY tags only: a 2.1" BWR
    connects but never answers it."""
    protocol = esl_ble.get("picksmart")
    with_led = {p.key for p in protocol.presets().values() if protocol.has_led(p)}
    assert with_led == {p.key for p in protocol.presets().values() if p.colors == "BWRY"}
    assert {"0x002E", "0x004E"} <= with_led
    assert "0x010B" not in with_led  # 2.1" EPD BWR


def test_picksmart_flash_led_refuses_a_model_without_an_led(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import FeatureUnsupported

    def no_connect(*args, **kwargs):
        raise AssertionError("must not connect")

    monkeypatch.setattr("custom_components.ble_esl.esl_ble.picksmart.validated_session", no_connect)
    protocol = esl_ble.get("picksmart")
    preset = protocol.preset_for("0x010B")
    with pytest.raises(FeatureUnsupported, match=r'2\.1" EPD BWR tags have no LED') as info:
        asyncio.run(
            protocol.flash_led(None, preset, rgb=(255, 255, 255), interval_ms=500, duration_s=10)
        )
    assert info.value.retryable is False


def test_a_model_without_an_led_is_unsupported_after_a_write(monkeypatch):
    from custom_components.ble_esl.esl_ble.base import LedFlash

    _fake_session(monkeypatch, [])

    class SomeModels(_LedProtocol):
        id = "tsome"

        def has_led(self, preset):
            return False

    protocol = SomeModels()
    result, trace = _write(protocol, LedFlash((255, 255, 255), 500, 10))
    assert result.success and result.led == "unsupported"
    assert protocol.events == ["write_session"] and trace.facts["led"] == "unsupported"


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


@pytest.mark.parametrize(
    "name,missing",
    [
        ("xte", "service"),
        ("xte", "write"),
        ("xte", "notify"),
        ("etag", "firmware"),
        ("wolink", "status"),
        ("easytag", "write"),
        ("picksmart", "image"),
        ("picksmart", "led"),
    ],
)
async def test_missing_gatt_refreshes_before_protocol_io(monkeypatch, name, missing):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.ble_esl.esl_ble import easytag, etag, picksmart, wolink, xte

    protocol = esl_ble.get(name)
    first, fresh = FakeClient(), FakeClient()
    if name == "picksmart":
        command = SimpleNamespace(uuid="0000fef1")
        image = SimpleNamespace(uuid="0000fef2")
        first.services = [SimpleNamespace(uuid="0000fef0", characteristics=[command])]
        fresh.services = [SimpleNamespace(uuid="0000fef0", characteristics=[command, image])]
    else:
        absent = {
            ("xte", "write"): xte.const.WRITE_UUID,
            ("xte", "notify"): xte.const.NOTIFY_UUID,
            ("easytag", "write"): easytag.const.WRITE_UUID,
            ("wolink", "status"): wolink.const.STATUS_CHAR,
        }.get((name, missing))
        for service, char in protocol.required_gatt:
            fresh.add_characteristic(service, char)
            if missing != "service" and char != absent:
                first.add_characteristic(service, char)
        if name == "etag":
            first.services.get_characteristic = lambda uuid: None
            fresh.services.get_characteristic = lambda uuid: (
                uuid == etag.const.FIRMWARE_UUID or None
            )

    connect = AsyncMock(side_effect=[first, fresh])
    monkeypatch.setattr(session_mod, "establish_connection", connect)
    trace = protocol.new_trace()
    send = AsyncMock(return_value=WriteResult(success=True))
    if missing == "led":
        monkeypatch.setattr(picksmart.writer, "flash_led", send)
        preset = next(p for p in protocol.PRESETS.values() if protocol.has_led(p))
        await protocol.flash_led(
            FakeDevice(), preset, rgb=(255, 0, 0), interval_ms=500, duration_s=5, trace=trace
        )
    else:
        monkeypatch.setattr(protocol, "write_session", send)
        preset = next(iter(protocol.PRESETS.values()))
        prepared = asyncio.get_running_loop().create_future()
        prepared.set_result(b"image")
        await protocol.write_prepared(FakeDevice(), preset, prepared, trace=trace)
    assert connect.await_count == 2
    assert connect.await_args.kwargs["use_services_cache"] is False
    assert first.disconnects == fresh.disconnects == 1
    send.assert_awaited_once()
    assert send.await_args.args[0] is fresh
    assert trace.failed_stage is None and trace.facts["gatt_cache_recovered"]
