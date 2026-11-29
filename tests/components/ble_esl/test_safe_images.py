"""Image loading limits for payloads an LLM wrote."""

from __future__ import annotations

import base64
import http.client
from io import BytesIO
import socket
import threading
import time
from unittest.mock import MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
from imagespec import RenderError
from PIL import Image
import pytest

from custom_components.ble_esl import safe_images
from custom_components.ble_esl.esl_ble.base import DevicePreset
from custom_components.ble_esl.payload_limits import validate_untrusted_payload
from custom_components.ble_esl.renderer import render_image
from custom_components.ble_esl.safe_images import (
    fetch_public_image,
    is_public_address,
    resolve_public_addresses,
)


def png_bytes(size=(8, 8)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, "red").save(buffer, "PNG")
    return buffer.getvalue()


def data_url(size=(8, 8)) -> str:
    return "data:image/png;base64," + base64.b64encode(png_bytes(size)).decode()


def addrinfo(*addresses: str):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 443)) for a in addresses]


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "192.168.1.5",
        "172.16.0.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "ff02::1",
        "fec0::1",
        "::ffff:10.0.0.1",
        "::ffff:127.0.0.1",
        "64:ff9b::a00:1",
        "2002:7f00:1::",
        "not an address",
    ],
)
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_public_address(address)


def test_resolve_requires_every_address_to_be_public() -> None:
    with (
        patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34", "10.0.0.5")),
        pytest.raises(RenderError, match="not a public address"),
    ):
        resolve_public_addresses("rebind.example", 443)
    with patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34")):
        assert resolve_public_addresses("example.com", 443) == ["93.184.216.34"]
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")),
        pytest.raises(RenderError, match="cannot be resolved"),
    ):
        resolve_public_addresses("nowhere.invalid", 443)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a.png",
        "file:///etc/passwd",
        "ftp://example.com/a",
        "https://u:p@x.com/a",
    ],
)
def test_fetch_refuses_other_urls(url: str) -> None:
    with pytest.raises(RenderError):
        fetch_public_image(url)


def test_fetch_refuses_private_host_without_connecting() -> None:
    with (
        patch("socket.getaddrinfo", return_value=addrinfo("127.0.0.1")),
        patch.object(safe_images, "_fetch_once") as fetch,
        pytest.raises(RenderError, match="not a public"),
    ):
        fetch_public_image("https://localhost/a.png")
    fetch.assert_not_called()


def test_fetch_checks_every_redirect_hop() -> None:
    answers = {"good.example": ["93.184.216.34"], "inner.example": ["10.1.2.3"]}

    def resolve(host, port, **kwargs):
        return addrinfo(*answers[host])

    with (
        patch("socket.getaddrinfo", side_effect=resolve),
        patch.object(
            safe_images, "_fetch_once", return_value=(302, "https://inner.example/x", b"")
        ) as fetch,
        pytest.raises(RenderError, match="not a public"),
    ):
        fetch_public_image("https://good.example/a.png")
    assert fetch.call_count == 1

    with (
        patch("socket.getaddrinfo", side_effect=resolve),
        patch.object(safe_images, "_fetch_once", return_value=(302, "http://good.example/x", b"")),
        pytest.raises(RenderError, match="only https"),
    ):
        fetch_public_image("https://good.example/a.png")


def test_fetch_limits_redirects_and_returns_image() -> None:
    with (
        patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34")),
        patch.object(safe_images, "_fetch_once", return_value=(302, "/again", b"")),
        pytest.raises(RenderError, match="too many times"),
    ):
        fetch_public_image("https://good.example/a.png")

    results = [(301, "/b.png", b""), (200, None, png_bytes())]
    with (
        patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34")),
        patch.object(safe_images, "_fetch_once", side_effect=results) as fetch,
    ):
        assert fetch_public_image("https://good.example/a.png") == png_bytes()
    assert fetch.call_args.args[2] == "/b.png"


def test_fetch_refuses_huge_pixel_count() -> None:
    big = png_bytes((6000, 6000))
    with (
        patch("socket.getaddrinfo", return_value=addrinfo("93.184.216.34")),
        patch.object(safe_images, "_fetch_once", return_value=(200, None, big)),
        pytest.raises(RenderError, match="pixel limit"),
    ):
        fetch_public_image("https://good.example/a.png")


def test_fetch_once_caps_the_body_and_reports_status() -> None:
    class Response:
        def __init__(self, status, body=b"", headers=None):
            self.status, self._body, self._headers = status, body, headers or {}

        def getheader(self, name):
            return self._headers.get(name)

        def read1(self, size):
            chunk, self._body = self._body[:size], self._body[size:]
            return chunk

    def connection(response):
        conn = MagicMock()
        conn.getresponse.return_value = response
        return conn

    def run(response, limit=100):
        with patch.object(safe_images, "_PinnedHTTPSConnection", return_value=connection(response)):
            return safe_images._fetch_once(
                "x.example", 443, "/a", ["93.184.216.34"], safe_images.time.monotonic() + 5, limit
            )

    assert run(Response(200, b"abc")) == (200, None, b"abc")
    assert run(Response(404))[0] == 404
    assert run(Response(302, headers={"Location": "/z"})) == (302, "/z", b"")
    with pytest.raises(RenderError, match="exceeds"):
        run(Response(200, b"x" * 500))
    with pytest.raises(RenderError, match="bytes, over"):
        run(Response(200, b"x", {"Content-Length": "500"}))


@pytest.mark.parametrize(
    "url",
    [
        "/etc/passwd",
        "relative.png",
        "file:///etc/passwd",
        "http://localhost/a.png",
        "http://example.com/a.png",
        "ftp://example.com/a.png",
        "https://u:p@example.com/a.png",
        "data:",
        "data:image/png;base64,!!!notbase64!!!",
        "data:image/png;base64," + base64.b64encode(b"not an image").decode(),
        None,
    ],
)
def test_validate_rejects_urls(url) -> None:
    with pytest.raises(ValueError):
        validate_untrusted_payload([{"type": "dlimg", "url": url}])


def test_validate_accepts_https_and_data_and_walks_containers() -> None:
    validate_untrusted_payload(
        [
            {"type": "dlimg", "url": "https://example.com/a.png"},
            {"type": "group", "elements": [{"type": "dlimg", "url": data_url()}]},
        ]
    )
    with pytest.raises(ValueError):
        validate_untrusted_payload(
            [
                {
                    "type": "group",
                    "elements": [
                        {"type": "stack", "elements": [{"type": "dlimg", "url": "/etc/passwd"}]}
                    ],
                }
            ]
        )


def test_validate_limits_extents_and_pixels() -> None:
    with pytest.raises(ValueError, match="canvas"):
        validate_untrusted_payload([{"type": "dlimg", "url": data_url(), "xsize": 100000}])
    with pytest.raises(ValueError, match="pixel limit"):
        validate_untrusted_payload([{"type": "dlimg", "url": data_url((6000, 6000))}])


def test_render_image_untrusted_refuses_local_files_and_private_hosts() -> None:
    preset = DevicePreset("t", "T", 64, 32, "BWRY")
    hass = MagicMock()
    for url in ("/etc/hosts", "https://127.0.0.1/a.png", "http://example.com/a.png"):
        element = {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": url}
        with pytest.raises(HomeAssistantError):
            render_image(hass, preset, [element], untrusted=True)
    element = {"type": "dlimg", "x": 0, "y": 0, "xsize": 8, "ysize": 8, "url": data_url()}
    assert render_image(hass, preset, [element], untrusted=True).size == (64, 32)


def test_resolve_is_bounded_by_the_deadline() -> None:
    release = threading.Event()

    def slow_lookup(*args, **kwargs):
        release.wait(5)
        return addrinfo("93.184.216.34")

    started = time.monotonic()
    with (
        patch("socket.getaddrinfo", side_effect=slow_lookup),
        pytest.raises(RenderError, match="timed out"),
    ):
        resolve_public_addresses("slow.example", 443, 0.2)
    release.set()
    assert time.monotonic() - started < 2
    with (
        patch("socket.getaddrinfo", side_effect=UnicodeError("label too long")),
        pytest.raises(RenderError, match="cannot be resolved"),
    ):
        resolve_public_addresses("x" * 100 + ".example", 443)


def test_pinned_connection_uses_checked_address_and_hostname_for_tls() -> None:
    raw = MagicMock(name="raw socket")
    wrapped = MagicMock(name="tls socket")
    context = MagicMock()
    context.wrap_socket.return_value = wrapped
    with (
        patch.object(safe_images, "client_context", return_value=context),
        patch("socket.create_connection", return_value=raw) as create,
    ):
        connection = safe_images._PinnedHTTPSConnection("img.example", 443, "93.184.216.34", 7.0)
        connection.connect()
    create.assert_called_once_with(("93.184.216.34", 443), 7.0)
    context.wrap_socket.assert_called_once_with(
        raw, server_hostname="img.example", do_handshake_on_connect=False
    )
    wrapped.do_handshake.assert_called_once()
    assert connection.sock is wrapped

    context.wrap_socket.side_effect = OSError("handshake")
    with (
        patch.object(safe_images, "client_context", return_value=context),
        patch("socket.create_connection", return_value=raw),
        pytest.raises(OSError),
    ):
        safe_images._PinnedHTTPSConnection("img.example", 443, "93.184.216.34", 7.0).connect()
    raw.close.assert_called_once()


class _Plain(http.client.HTTPConnection):
    """The pinned connection without TLS, aimed at a local test server."""

    port_override = 0

    def __init__(self, host, port, address, timeout):
        super().__init__("127.0.0.1", self.port_override, timeout=timeout)


def _serve(handler):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def run():
        conn, _ = server.accept()
        try:
            handler(conn)
        except OSError:
            pass
        finally:
            conn.close()
            server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return server.getsockname()[1], thread


@pytest.mark.parametrize("drip", ["headers", "body"])
def test_fetch_once_enforces_the_overall_deadline(socket_enabled, drip: str) -> None:
    def slow(conn):
        conn.recv(4096)
        if drip == "body":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        for _ in range(100):
            conn.sendall(b"x" if drip == "body" else b"H")
            time.sleep(0.2)

    port, thread = _serve(slow)
    plain = type("P", (_Plain,), {"port_override": port})
    started = time.monotonic()
    with (
        patch.object(safe_images, "_PinnedHTTPSConnection", plain),
        pytest.raises(RenderError, match="timed out"),
    ):
        safe_images._fetch_once(
            "x.example", 443, "/a", ["93.184.216.34"], time.monotonic() + 1.0, 100000
        )
    assert time.monotonic() - started < 3
    thread.join(5)


def test_fetch_once_reads_a_fast_body_from_a_real_socket(socket_enabled) -> None:
    def fast(conn):
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")

    port, thread = _serve(fast)
    plain = type("P", (_Plain,), {"port_override": port})
    with patch.object(safe_images, "_PinnedHTTPSConnection", plain):
        result = safe_images._fetch_once(
            "x.example", 443, "/a", ["93.184.216.34"], time.monotonic() + 5, 100
        )
    assert result == (200, None, b"abc")
    thread.join(5)
