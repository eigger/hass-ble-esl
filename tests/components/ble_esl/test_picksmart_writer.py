"""Tests for PickSmart BLE writer, 4-step handshake, and stall detection."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from blesession import (
    ConnectFailed,
    GattMismatch,
    NotificationTimeout,
    SessionTrace,
    WriteTimeout,
    session as session_mod,
)
from PIL import Image
import pytest

from custom_components.ble_esl import esl_ble
from custom_components.ble_esl.esl_ble.picksmart.devices import PRESETS
from custom_components.ble_esl.esl_ble.picksmart.writer import (
    PickSmartError,
    PickSmartSession,
    prepare,
)

CMD_UUID = "0000fef1-0000-1000-8000-00805f9b34fb"
IMG_UUID = "0000fef2-0000-1000-8000-00805f9b34fb"
MAC = "AA:BB:CC:DD:EE:FF"


def test_picksmart_handshake_flow():
    """Verify 4-step request-response handshake flow."""

    async def _test():
        mock_client = MagicMock()

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID:
                if data[0] == 0x01:
                    # Step 1 response: 01 F4 00
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    # Step 2 response: 02
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    # Step 3 response: 05 00 + part 0 (4B LE)
                    mock_client._handler(None, bytearray([0x05, 0x00, 0x00, 0x00, 0x00, 0x00]))
            elif char == IMG_UUID:
                # Step 4 response: request next part or signal completion (large part)
                part = int.from_bytes(data[:4], "little")
                next_part = part + 1
                resp = bytearray([0x05, 0x00]) + next_part.to_bytes(4, "little")
                mock_client._handler(None, resp)

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        img = Image.new("RGB", (296, 128), "white")
        result = await client.send(prepare(PRESETS["0x0033"], img, MAC), quicklz=False)

        assert result.success is True

    asyncio.run(_test())


def test_picksmart_stall_detection():
    """Verify stall error is raised when device requests the same part 6 times."""

    async def _test():
        mock_client = MagicMock()

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID:
                if data[0] == 0x01:
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    mock_client._handler(None, bytearray([0x05, 0x00, 0x00, 0x00, 0x00, 0x00]))
            elif char == IMG_UUID:
                # Repeat same part 0 repeatedly
                mock_client._handler(None, bytearray([0x05, 0x00, 0x00, 0x00, 0x00, 0x00]))

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        trace = SessionTrace()
        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        img = Image.new("RGB", (296, 128), "white")

        with pytest.raises(PickSmartError, match=r"Transfer stalled: part 0/\d+ requested 6 times"):
            await client.send(prepare(PRESETS["0x0033"], img, MAC), quicklz=False, trace=trace)
        # One send per request: the initial one plus five resends.
        img_writes = [
            c for c in mock_client.write_gatt_char.await_args_list if c.args[0] == IMG_UUID
        ]
        assert len(img_writes) == 6
        # A stall is when the counters matter: they land on the trace even
        # though the loop never ended.
        facts = trace.facts
        assert facts["sends"] == 6 and facts["resends"] == 5
        assert facts["completed_by_tag"] is False
        assert facts["parts"] == 40 and facts["round_trip_ms"] >= 0
        assert {"handshake", "transfer"} <= trace.timings.keys()
        assert trace.failed_stage == "transfer"

    asyncio.run(_test())


def test_picksmart_recovers_from_resend_requests(monkeypatch):
    """A tag re-requesting a part a few times is served, not treated as a stall."""

    async def _test():
        monkeypatch.setattr(
            "custom_components.ble_esl.esl_ble.picksmart.writer.RESEND_BACKOFF_S", 0.0
        )
        mock_client = MagicMock()
        requests_for_part3 = 0

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            nonlocal requests_for_part3
            if char == CMD_UUID:
                if data[0] == 0x01:
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    mock_client._handler(None, bytearray([0x05, 0x00]) + (0).to_bytes(4, "little"))
            elif char == IMG_UUID:
                part = int.from_bytes(data[0:4], "little")
                # Reject part 3 four times (5 requests in total), then accept it.
                if part == 3 and requests_for_part3 < 4:
                    requests_for_part3 += 1
                    nxt = 3
                else:
                    nxt = part + 1
                mock_client._handler(None, bytearray([0x05, 0x00]) + nxt.to_bytes(4, "little"))

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        result = await client.send(
            prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC), quicklz=False
        )

        assert result.success is True
        sent_parts = [
            int.from_bytes(c.args[1][0:4], "little")
            for c in mock_client.write_gatt_char.await_args_list
            if c.args[0] == IMG_UUID
        ]
        assert sent_parts.count(3) == 5
        assert sorted(set(sent_parts)) == list(range(max(sent_parts) + 1))  # every part sent

    asyncio.run(_test())


WRITER = "custom_components.ble_esl.esl_ble.picksmart.writer"


def _fast_probe(monkeypatch, timeout=0.02, attempts=3, settle=0.0):
    monkeypatch.setattr(f"{WRITER}.START_PROBE_TIMEOUT_S", timeout)
    monkeypatch.setattr(f"{WRITER}.START_PROBE_ATTEMPTS", attempts)
    monkeypatch.setattr(f"{WRITER}.NOTIFY_SETTLE_S", settle)


def test_picksmart_slow_start_write_is_not_a_silent_tag(monkeypatch):
    """The probe timeout bounds the wait for the reply, not the write itself."""

    async def _test():
        _fast_probe(monkeypatch, timeout=0.02)
        mock_client = MagicMock()
        starts = 0

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            nonlocal starts
            if char == CMD_UUID and data[0] == 0x01:
                starts += 1
                await asyncio.sleep(0.1)  # slower than the probe timeout
                mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
            elif char == CMD_UUID and data[0] == 0x02:
                mock_client._handler(None, bytearray([0x02]))
            elif char == CMD_UUID and data[0] == 0x03:
                mock_client._handler(None, bytearray([0x05, 0x00]) + (0).to_bytes(4, "little"))
            elif char == IMG_UUID:
                part = int.from_bytes(data[0:4], "little")
                mock_client._handler(
                    None, bytearray([0x05, 0x00]) + (part + 1).to_bytes(4, "little")
                )

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        await client.send(
            prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
            quicklz=False,
            trace=SessionTrace(),
        )
        assert starts == 1

    asyncio.run(_test())


def test_picksmart_a_hung_start_write_is_not_probed_again(monkeypatch):
    """A START write that never returns is the adapter or proxy, not a tag that
    has not woken yet: it is a WriteTimeout straight away, not N silent probes."""

    async def _test():
        _fast_probe(monkeypatch, timeout=0.02)
        monkeypatch.setattr(f"{WRITER}.REPLY_TIMEOUT_S", 0.05)
        mock_client = MagicMock()
        starts = 0

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            nonlocal starts
            if char == CMD_UUID and data[0] == 0x01:
                starts += 1
                await asyncio.sleep(3600)

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        with pytest.raises(WriteTimeout) as info:
            await client.send(
                prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
                quicklz=False,
                trace=SessionTrace(),
            )
        assert info.value.step == "START" and starts == 1

    asyncio.run(_test())


def test_picksmart_start_is_probed_until_the_tag_answers(monkeypatch):
    """A START the tag drops (not ready after subscribing) is resent; the
    first answered one proves subscription and readiness end to end."""

    async def _test():
        _fast_probe(monkeypatch)
        mock_client = MagicMock()
        starts = 0

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            nonlocal starts
            if char == CMD_UUID and data[0] == 0x01:
                starts += 1
                if starts < 3:
                    return  # dropped: tag not ready yet
                mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
            elif char == CMD_UUID and data[0] == 0x02:
                mock_client._handler(None, bytearray([0x02]))
            elif char == CMD_UUID and data[0] == 0x03:
                mock_client._handler(None, bytearray([0x05, 0x00]) + (0).to_bytes(4, "little"))
            elif char == IMG_UUID:
                part = int.from_bytes(data[0:4], "little")
                mock_client._handler(
                    None, bytearray([0x05, 0x00]) + (part + 1).to_bytes(4, "little")
                )

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        trace = SessionTrace()
        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        result = await client.send(
            prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
            quicklz=False,
            trace=trace,
        )

        assert result.success is True
        assert starts == 3
        assert trace.facts["start_probes"] == 3
        assert trace.facts["parts"] == 40 == trace.facts["sends"]
        assert trace.facts["resends"] == 0
        assert {"settle_s", "round_trip_ms"} <= trace.facts.keys()
        assert {"handshake", "transfer"} <= trace.timings.keys()

    asyncio.run(_test())


def test_picksmart_start_probes_exhausted_is_descriptive(monkeypatch):
    """A tag that never answers START fails after the probe budget with a
    message naming what was tried, not ''."""

    async def _test():
        _fast_probe(monkeypatch)
        mock_client = MagicMock()
        mock_client.start_notify = AsyncMock()
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()  # never answers

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        with pytest.raises(
            NotificationTimeout, match=r"No response from tag to START after 3 probes"
        ):
            await client.send(
                prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
                quicklz=False,
            )
        starts = [c for c in mock_client.write_gatt_char.await_args_list if c.args[1][0] == 0x01]
        assert len(starts) == 3

        # A tag without the two characteristics fails before any protocol
        # stage: the trace says the session itself is where it died.
        monkeypatch.setattr(
            session_mod, "establish_connection", AsyncMock(return_value=mock_client)
        )
        mock_client.services = []
        trace = SessionTrace()
        with pytest.raises(GattMismatch, match="insufficient characteristics"):
            await esl_ble.get("picksmart").write_prepared(
                MagicMock(address=MAC), PRESETS["0x0033"], _done(b""), trace=trace
            )
        assert trace.failed_primary == "session"
        assert {"connect", "session"} <= trace.timings.keys()

    asyncio.run(_test())


def test_picksmart_timeout_after_start_is_descriptive(monkeypatch):
    """Once START is answered, a later step that times out names that step."""

    async def _test():
        _fast_probe(monkeypatch)
        monkeypatch.setattr(f"{WRITER}.REPLY_TIMEOUT_S", 0.05)
        mock_client = MagicMock()

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID and data[0] == 0x01:
                mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
            # SIZE is never answered

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)
        with pytest.raises(
            NotificationTimeout, match=r"No response from device within 0\.05s after SIZE"
        ):
            await client.send(
                prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
                quicklz=False,
            )

    asyncio.run(_test())


def test_picksmart_update_image_entrypoint(monkeypatch):
    """Verify update_image dynamically resolves UUIDs, writes image, and disconnects."""

    async def _test():
        mock_ble_device = MagicMock()
        mock_ble_device.address = MAC

        mock_svc = MagicMock()
        mock_svc.uuid = "0000fef0-0000-1000-8000-00805f9b34fb"

        char1 = MagicMock()
        char1.uuid = CMD_UUID
        char2 = MagicMock()
        char2.uuid = IMG_UUID
        mock_svc.characteristics = [char1, char2]

        mock_client = MagicMock()
        mock_client.is_connected = True
        mock_client.services = [mock_svc]
        mock_client.disconnect = AsyncMock()

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID:
                if data[0] == 0x01:
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    mock_client._handler(None, bytearray([0x05, 0x00, 0x00, 0x00, 0x00, 0x00]))
            elif char == IMG_UUID:
                part = int.from_bytes(data[:4], "little")
                next_part = part + 1
                resp = bytearray([0x05, 0x00]) + next_part.to_bytes(4, "little")
                mock_client._handler(None, resp)

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        async def mock_establish(*args, **kwargs):
            return mock_client

        monkeypatch.setattr(session_mod, "establish_connection", mock_establish)

        img = Image.new("RGB", (296, 128), "white")
        result = await esl_ble.get("picksmart").write_image(mock_ble_device, PRESETS["0x0033"], img)

        assert result.success is True
        assert mock_client.disconnect.called

    asyncio.run(_test())


def test_connection_failure_raises_connect_failed(monkeypatch):
    """establish_connection errors surface as ConnectFailed, stage `connect`."""

    async def _test():
        mock_ble_device = MagicMock()
        mock_ble_device.address = "AA:BB:CC:DD:EE:FF"

        async def mock_establish(*args, **kwargs):
            raise OSError("unavailable")

        monkeypatch.setattr(session_mod, "establish_connection", mock_establish)

        img = Image.new("RGB", (296, 128), "white")
        trace = SessionTrace()
        with pytest.raises(ConnectFailed, match="unavailable"):
            await esl_ble.get("picksmart").write_image(
                mock_ble_device, PRESETS["0x0028"], img, trace=trace
            )
        assert trace.failed_stage == "connect"

    asyncio.run(_test())


def test_connection_starts_before_encode_finishes(monkeypatch):
    """Encoding overlaps connecting instead of delaying it."""
    import time

    async def _test():
        encode_done_at = None

        def slow_prepare(*args, **kwargs):
            nonlocal encode_done_at
            time.sleep(0.15)
            encode_done_at = time.monotonic()
            return b""

        connect_started_at = None

        async def connect(*args, **kwargs):
            nonlocal connect_started_at
            connect_started_at = time.monotonic()
            await asyncio.sleep(0)  # a real connect yields to the loop
            raise OSError("stop here")

        monkeypatch.setattr(esl_ble.get("picksmart"), "prepare_image", slow_prepare)
        monkeypatch.setattr(session_mod, "establish_connection", connect)

        mock_ble_device = MagicMock()
        mock_ble_device.address = "AA:BB:CC:DD:EE:FF"
        with pytest.raises(ConnectFailed, match="stop here"):
            await esl_ble.get("picksmart").write_image(
                mock_ble_device, PRESETS["0x0028"], Image.new("RGB", (296, 128))
            )
        await asyncio.sleep(0.2)  # let the encode thread finish

        assert connect_started_at < encode_done_at

    asyncio.run(_test())


@pytest.mark.parametrize(
    ("frame", "at", "expect"),
    [
        (bytes([0x05, 0x08, 0, 0, 0, 0]), "last", "completed"),
        (bytes([0x05, 0x08, 0, 0, 0, 0]), 1, r"Tag reported completion after part 1/\d+"),
        (
            bytes([0x05, 0x01, 0, 0, 0, 0]),
            "last",
            r"Unexpected reply after part \d+/\d+: 050100000000",
        ),
        (bytes([0x07]), 1, r"Unexpected reply after part 1/\d+: 07"),
    ],
    ids=["complete-after-last", "complete-too-early", "unknown-after-last", "unknown-early"],
)
def test_picksmart_transfer_end_frames(frame, at, expect):
    """05 08 is the tag's completion frame (seen after the last part on every
    tag tested); it is accepted only there. Any other non-'next part' reply
    fails the transfer wherever it arrives."""

    async def _test():
        mock_client = MagicMock()
        payload_parts = None

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID:
                if data[0] == 0x01:
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    mock_client._handler(None, bytearray([0x05, 0x00]) + (0).to_bytes(4, "little"))
            elif char == IMG_UUID:
                part = int.from_bytes(data[0:4], "little")
                end_at = payload_parts - 1 if at == "last" else at
                if part == end_at:
                    mock_client._handler(None, bytearray(frame))
                else:
                    mock_client._handler(
                        None, bytearray([0x05, 0x00]) + (part + 1).to_bytes(4, "little")
                    )

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        from custom_components.ble_esl.esl_ble.picksmart.image import encode_image

        img = Image.new("RGB", (296, 128), "white")
        payload_parts = (len(encode_image(img, PRESETS["0x0033"])) + 239) // 240
        trace = SessionTrace()
        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC)

        if expect == "completed":
            result = await client.send(
                prepare(PRESETS["0x0033"], img, MAC), quicklz=False, trace=trace
            )
            assert result.success is True
            assert trace.facts["completed_by_tag"] is True
        else:
            with pytest.raises(PickSmartError, match=expect):
                await client.send(prepare(PRESETS["0x0033"], img, MAC), quicklz=False, trace=trace)

    asyncio.run(_test())


def _done(value):
    fut = asyncio.get_event_loop().create_future()
    fut.set_result(value)
    return fut


def test_failed_start_probes_carry_timing(monkeypatch):
    """When every START goes unanswered, the trace still says how many
    probes were sent, so the settle/probe budget can be tuned."""

    async def _test():
        _fast_probe(monkeypatch)
        mock_client = MagicMock(is_connected=True, disconnect=AsyncMock())
        mock_client.start_notify = AsyncMock()
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock()  # never answers
        char = MagicMock(uuid="0000fef1-0000-1000-8000-00805f9b34fb")
        char2 = MagicMock(uuid="0000fef2-0000-1000-8000-00805f9b34fb")
        mock_client.services = [
            MagicMock(uuid="0000fef0-0000-1000-8000-00805f9b34fb", characteristics=[char, char2])
        ]
        monkeypatch.setattr(
            session_mod, "establish_connection", AsyncMock(return_value=mock_client)
        )

        prepared = asyncio.get_running_loop().create_future()
        prepared.set_result(b"\x00" * 480)
        trace = esl_ble.get("picksmart").new_trace()
        with pytest.raises(NotificationTimeout, match="after 3 probes"):
            await esl_ble.get("picksmart").write_prepared(
                MagicMock(address=MAC), PRESETS["0x0033"], prepared, trace=trace
            )

        assert trace.facts["start_probes"] == 3
        assert trace.facts["settle_s"] == 0.0
        assert {"connect", "handshake", "session"} <= trace.timings.keys()
        assert (trace.failed_primary, trace.failed_detail) == ("auth", "handshake")

    asyncio.run(_test())


def test_pacing_applies_to_image_parts_not_the_handshake(monkeypatch):
    """A paced retry slows the IMAGE_DATA parts only; START/SIZE/IMAGE START
    are replied to by the tag and gain nothing from a pause."""

    async def _test():
        _fast_probe(monkeypatch)
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(
            "custom_components.ble_esl.esl_ble.picksmart.writer.asyncio.sleep", fake_sleep
        )
        mock_client = MagicMock()

        async def mock_start_notify(char, handler):
            mock_client._handler = handler

        async def mock_write(char, data, response=False):
            if char == CMD_UUID:
                if data[0] == 0x01:
                    mock_client._handler(None, bytearray([0x01, 0xF4, 0x00]))
                elif data[0] == 0x02:
                    mock_client._handler(None, bytearray([0x02]))
                elif data[0] == 0x03:
                    mock_client._handler(None, bytearray([0x05, 0x00]) + (0).to_bytes(4, "little"))
            elif char == IMG_UUID:
                part = int.from_bytes(data[0:4], "little")
                mock_client._handler(
                    None, bytearray([0x05, 0x00]) + (part + 1).to_bytes(4, "little")
                )

        mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
        mock_client.stop_notify = AsyncMock()
        mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)

        trace = SessionTrace()
        client = PickSmartSession(mock_client, CMD_UUID, IMG_UUID, MAC, pacing_s=0.05)
        result = await client.send(
            prepare(PRESETS["0x0033"], Image.new("RGB", (296, 128), "white"), MAC),
            quicklz=False,
            trace=trace,
        )

        assert result.success is True
        assert sleeps == [0.05] * trace.facts["parts"]  # one per part, none for the handshake

    asyncio.run(_test())


# ── LED ──────────────────────────────────────────────────────────────────

LED_FRAME = bytes.fromhex("22ffffff f4010a00 0000".replace(" ", ""))


def _led_client(on_frame):
    """A fake client; `on_frame(count, data, handler)` decides what the tag answers."""
    mock_client = MagicMock()
    sent: list[bytes] = []

    async def mock_start_notify(char, handler):
        mock_client._handler = handler

    async def mock_write(char, data, response=False):
        assert char == CMD_UUID
        sent.append(bytes(data))
        on_frame(len(sent), bytes(data), mock_client._handler)

    mock_client.start_notify = AsyncMock(side_effect=mock_start_notify)
    mock_client.stop_notify = AsyncMock()
    mock_client.write_gatt_char = AsyncMock(side_effect=mock_write)
    return mock_client, sent


def test_picksmart_flash_led_is_acknowledged_by_the_echo(monkeypatch):
    async def _test():
        _fast_probe(monkeypatch)
        client, sent = _led_client(lambda n, data, handler: handler(None, bytearray(data)))
        trace = SessionTrace()
        await PickSmartSession(client, CMD_UUID, IMG_UUID, MAC).flash_led(
            (255, 255, 255), 500, 10, trace=trace
        )
        assert sent == [LED_FRAME]
        assert trace.facts["led_probes"] == 1
        assert "handshake" in trace.timings

    asyncio.run(_test())


def test_picksmart_flash_led_wrong_echo_is_an_error(monkeypatch):
    async def _test():
        _fast_probe(monkeypatch)
        client, _ = _led_client(
            lambda n, data, handler: handler(None, bytearray(b"\x22\x00\x00\x00\xf4\x01\x0a\0\0\0"))
        )
        with pytest.raises(PickSmartError, match="Unexpected LED response: 22000000f4010a000000"):
            await PickSmartSession(client, CMD_UUID, IMG_UUID, MAC).flash_led(
                (255, 255, 255), 500, 10
            )

    asyncio.run(_test())


def test_picksmart_flash_led_resends_a_dropped_first_frame(monkeypatch):
    async def _test():
        _fast_probe(monkeypatch)

        def answer(count, data, handler):
            if count >= 2:
                handler(None, bytearray(data))

        client, sent = _led_client(answer)
        trace = SessionTrace()
        await PickSmartSession(client, CMD_UUID, IMG_UUID, MAC).flash_led(
            (255, 255, 255), 500, 10, trace=trace
        )
        assert sent == [LED_FRAME, LED_FRAME]
        assert trace.facts["led_probes"] == 2

    asyncio.run(_test())


def test_picksmart_flash_led_hung_write_is_not_probed_again(monkeypatch):
    """A write that never returns is the adapter, not a silent tag: WriteTimeout after one write."""

    async def _test():
        _fast_probe(monkeypatch)
        monkeypatch.setattr(f"{WRITER}.REPLY_TIMEOUT_S", 0.05)

        client, sent = _led_client(lambda *a: None)

        async def mock_write(char, data, response=False):
            sent.append(bytes(data))
            await asyncio.sleep(3600)

        client.write_gatt_char = AsyncMock(side_effect=mock_write)
        with pytest.raises(WriteTimeout) as info:
            await PickSmartSession(client, CMD_UUID, IMG_UUID, MAC).flash_led(
                (255, 255, 255), 500, 10
            )
        assert info.value.step == "LED" and len(sent) == 1

    asyncio.run(_test())


def test_picksmart_protocol_flash_led_connects_and_sends(monkeypatch):
    """PickSmartProtocol.flash_led: ble_session, then the characteristic lookup, then the frame."""
    import contextlib

    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol

    async def _test():
        _fast_probe(monkeypatch)
        client, sent = _led_client(lambda n, data, handler: handler(None, bytearray(data)))
        char = lambda uuid: MagicMock(uuid=uuid)  # noqa: E731
        client.services = [
            MagicMock(
                uuid="0000fef0-0000-1000-8000-00805f9b34fb",
                characteristics=[char(IMG_UUID), char(CMD_UUID)],
            )
        ]
        opened = []

        @contextlib.asynccontextmanager
        async def fake_session(ble_device, validate, **kwargs):
            opened.append((ble_device, kwargs))
            yield client

        monkeypatch.setattr(
            "custom_components.ble_esl.esl_ble.picksmart.validated_session", fake_session
        )
        device = MagicMock(address=MAC)
        protocol = PickSmartProtocol()
        await protocol.flash_led(
            device, PRESETS["0x002E"], rgb=(255, 0, 0), interval_ms=500, duration_s=10
        )
        assert opened[0][0] is device
        assert sent == [bytes.fromhex("22ff0000f4010a000000")]

    asyncio.run(_test())


def test_picksmart_after_write_sends_the_led_frame(monkeypatch):
    """The hook of write_prepared(led=...): the same frame and lookup as flash_led."""
    from custom_components.ble_esl.esl_ble.base import LedFlash
    from custom_components.ble_esl.esl_ble.picksmart import PickSmartProtocol

    async def _test():
        _fast_probe(monkeypatch)
        client, sent = _led_client(lambda n, data, handler: handler(None, bytearray(data)))
        client.services = [
            MagicMock(
                uuid="0000fef0-0000-1000-8000-00805f9b34fb",
                characteristics=[MagicMock(uuid=IMG_UUID), MagicMock(uuid=CMD_UUID)],
            )
        ]
        await PickSmartProtocol().after_write(
            client, MAC, PRESETS["0x0033"], led=LedFlash((0, 255, 0), 500, 10), trace=SessionTrace()
        )
        assert sent == [bytes.fromhex("2200ff00f4010a000000")]

    asyncio.run(_test())


def test_picksmart_flash_led_silent_tag_times_out(monkeypatch):
    async def _test():
        _fast_probe(monkeypatch)
        client, sent = _led_client(lambda n, data, handler: None)
        with pytest.raises(NotificationTimeout, match="No response from tag to the LED command"):
            await PickSmartSession(client, CMD_UUID, IMG_UUID, MAC).flash_led(
                (255, 255, 255), 500, 10
            )
        assert len(sent) == 3

    asyncio.run(_test())
