"""Image loading limits for payloads written by a language model.

A payload from the LLM API can be steered by text the agent read somewhere
(prompt injection), so its `dlimg` elements get far less than a payload an
administrator wrote: no local files, and remote images only over https from
hosts whose addresses are all public. The fetcher resolves the host itself,
connects to the address it checked (so a DNS answer that changes in between
does nothing), follows a few redirects and re-checks every hop.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import http.client
import io
import ipaddress
import math
import socket
import threading
import time
from typing import Any
import urllib.parse

from homeassistant.util.ssl import client_context
from imagespec import RenderError
from imagespec.registry import get_spec
from imagespec.spec import UNSET
from imagespec.utils import to_number
from PIL import Image

MAX_UNTRUSTED_IMAGE_BYTES = 5 * 1024 * 1024
"""Largest image an untrusted payload may load (downloaded or inline)."""
MAX_UNTRUSTED_IMAGE_PIXELS = 25_000_000
"""Largest decoded size (width x height) an untrusted payload may load."""
FETCH_TIMEOUT_S = 15.0
"""Deadline for one download, redirects included."""
MAX_REDIRECTS = 3

_CHUNK = 64 * 1024
_USER_AGENT = "HomeAssistant-ble_esl"

# NAT64 well-known prefix (RFC 6052): the last 32 bits are an IPv4 address.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public_address(address: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is on the public internet.

    Rejects private, loopback, link-local, shared (CGNAT), multicast, reserved
    and unspecified addresses, and IPv6 forms that carry an IPv4 address
    (IPv4-mapped, 6to4, Teredo, NAT64) unless that address is public too.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if ip in _NAT64:
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if any(not is_public_address(v4) for v4 in embedded):
            return False
    return (
        ip.is_global
        and not ip.is_multicast
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_unspecified
        and not getattr(ip, "is_site_local", False)
    )


def resolve_public_addresses(host: str, port: int) -> list[str]:
    """The addresses of `host`, all of which must be public (blocking DNS)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as err:
        raise RenderError(f"image host {host!r} cannot be resolved: {err}") from err
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise RenderError(f"image host {host!r} has no address")
    for address in addresses:
        if not is_public_address(address.split("%", 1)[0]):
            raise RenderError(f"image host {host!r} is not a public address; refused")
    return addresses


def _split(url: str) -> tuple[str, int, str]:
    """(host, port, request target) of an https URL, or RenderError."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or 443
    except ValueError as err:
        raise RenderError(f"invalid image URL: {err}") from err
    if parts.scheme.lower() != "https":
        raise RenderError("only https image URLs are allowed")
    if not parts.hostname:
        raise RenderError("image URL has no host")
    if parts.username is not None or parts.password is not None:
        raise RenderError("image URLs with credentials are not allowed")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return parts.hostname, port, target


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connects to an address that was already checked, verifying the host's certificate."""

    def __init__(self, host: str, port: int, address: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._address = address
        self._tls = client_context()

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        # Visible to the deadline watchdog during the TLS handshake too.
        self.sock = sock
        try:
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def _read_body(response: Any, deadline: float, max_bytes: int) -> bytes:
    """Read a response body up to a byte cap; the watchdog in _fetch_once ends a slow one."""
    body = bytearray()
    while chunk := response.read1(_CHUNK):
        body += chunk
        if len(body) > max_bytes:
            raise RenderError(f"image exceeds the {max_bytes} byte limit")
        if time.monotonic() > deadline:
            raise RenderError("image download timed out")
    return bytes(body)


def _fetch_once(
    host: str, port: int, target: str, addresses: list[str], deadline: float, max_bytes: int
) -> tuple[int, str | None, bytes]:
    """One GET without following redirects: (status, Location, body).

    A timer shuts the socket down at the deadline, so a server that answers a
    byte at a time (a socket timeout applies to each read, not to the whole
    download) cannot hold the thread: connecting, headers and body are all
    covered.
    """
    last_error: Exception | None = None
    for address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RenderError("image download timed out")
        connection = _PinnedHTTPSConnection(host, port, address, remaining)
        expired = threading.Event()

        def cut(connection: Any = connection, expired: threading.Event = expired) -> None:
            expired.set()
            sock = connection.sock
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

        watchdog = threading.Timer(remaining, cut)
        watchdog.daemon = True
        watchdog.start()
        try:
            connection.request(
                "GET", target, headers={"User-Agent": _USER_AGENT, "Accept": "image/*"}
            )
            response = connection.getresponse()
            if 300 <= response.status < 400:
                return response.status, response.getheader("Location"), b""
            if response.status != 200:
                return response.status, None, b""
            declared = response.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise RenderError(f"image is {declared} bytes, over the {max_bytes} byte limit")
            body = _read_body(response, deadline, max_bytes)
            if expired.is_set():
                raise RenderError("image download timed out")
            if declared and declared.isdigit() and len(body) != int(declared):
                raise RenderError("image download was cut short")
            return 200, None, body
        except (OSError, http.client.HTTPException) as err:
            if expired.is_set() or time.monotonic() >= deadline:
                raise RenderError("image download timed out") from err
            last_error = err
        finally:
            watchdog.cancel()
            connection.close()
    raise RenderError(f"image download from {host!r} failed: {last_error}")


def fetch_public_image(url: str) -> bytes:
    """Download an image from a public https host (blocking; for imagespec's image_fetcher)."""
    deadline = time.monotonic() + FETCH_TIMEOUT_S
    for _hop in range(MAX_REDIRECTS + 1):
        host, port, target = _split(url)
        addresses = resolve_public_addresses(host, port)
        status, location, body = _fetch_once(
            host, port, target, addresses, deadline, MAX_UNTRUSTED_IMAGE_BYTES
        )
        if 300 <= status < 400:
            if not location:
                raise RenderError(f"image host answered {status} without a Location")
            url = urllib.parse.urljoin(url, location)
            continue
        if status != 200:
            raise RenderError(f"image host answered HTTP {status}")
        check_image_size(body)
        return body
    raise RenderError("image URL redirected too many times")


def check_image_size(data: bytes) -> None:
    """Refuse an image whose decoded size is huge (reads the header only)."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
    except Exception as err:
        raise RenderError(f"not a readable image: {err}") from err
    if width * height > MAX_UNTRUSTED_IMAGE_PIXELS:
        raise RenderError(
            f"image is {width}x{height} pixels, over the {MAX_UNTRUSTED_IMAGE_PIXELS} pixel limit"
        )


def _decode_data_url(url: str) -> bytes:
    """The bytes of a `data:` URL, read as imagespec reads them."""
    meta, sep, raw = url[5:].partition(",")
    if not sep:
        raise ValueError("dlimg: invalid data URL")
    if meta.endswith(";base64"):
        try:
            return base64.b64decode(raw + "=" * (-len(raw) % 4))
        except (ValueError, binascii.Error) as err:
            raise ValueError("dlimg: invalid base64 in data URL") from err
    return urllib.parse.unquote_to_bytes(raw)


def validate_dlimg_url(url: Any, *, decode: bool = True) -> None:
    """Allow `data:` URLs and https URLs only; raises ValueError otherwise.

    With `decode`, an inline image is also decoded far enough to check its
    byte and pixel size.
    """
    if not isinstance(url, str):
        raise ValueError("dlimg: url must be a string")
    lowered = url.strip().lower()
    if lowered.startswith("https://"):
        try:
            _split(url.strip())
        except RenderError as err:
            raise ValueError(f"dlimg: {err}") from err
        return
    if lowered.startswith("data:"):
        # base64 inflates by 4/3; the cap is on the decoded image.
        if len(url) > MAX_UNTRUSTED_IMAGE_BYTES * 4 // 3 + 1024:
            raise ValueError(f"dlimg: inline image is over {MAX_UNTRUSTED_IMAGE_BYTES} bytes")
        if decode:
            data = _decode_data_url(url.strip())
            if len(data) > MAX_UNTRUSTED_IMAGE_BYTES:
                raise ValueError(f"dlimg: inline image is over {MAX_UNTRUSTED_IMAGE_BYTES} bytes")
            try:
                check_image_size(data)
            except RenderError as err:
                raise ValueError(f"dlimg: {err}") from err
        return
    raise ValueError(
        "dlimg: url must be an https:// URL or a data: URL (local files and http are not allowed)"
    )


MAX_UNTRUSTED_EXTENT = 4096
"""Largest size or distance a payload element may ask for (px); a canvas is under 2000."""
MAX_ELEMENTS = 200
"""Elements in a payload, containers' children included."""
MAX_NODES = 5000
"""Values of every kind in a payload (a table's cells, a chart's points)."""
MAX_DEPTH = 8
MAX_PLOT_SECONDS = 7 * 86400
"""Longest history window a `plot` may read."""
MAX_PLOT_ENTITIES = 8
"""Most entities all `plot` elements of a payload may read."""
MAX_DPI = 600
# Numbers that are data, not sizes: they may be large.
_DATA_KEYS = frozenset(
    {"min", "max", "low", "high", "progress", "level", "rating", "min_value", "max_value"}
)
# Whose values are free text or lists, never a size.
_FREE_KEYS = frozenset({"value", "data", "values", "url", "entity"})


def _number(value: Any) -> float | None:
    """A value as imagespec reads it (numeric strings count), or None if it is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = to_number(value)
        except ValueError:
            return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _check_number(key: str, value: float) -> None:
    if not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number")
    if key in _DATA_KEYS:
        return
    if key == "duration":
        if abs(value) > MAX_PLOT_SECONDS:
            raise ValueError(f"duration={value:g} is over the {MAX_PLOT_SECONDS} second limit")
    elif key == "dpi":
        if not 0 < value <= MAX_DPI:
            raise ValueError(f"dpi must be between 1 and {MAX_DPI}")
    elif abs(value) > MAX_UNTRUSTED_EXTENT:
        raise ValueError(f"{key}={value:g} is over the {MAX_UNTRUSTED_EXTENT} limit")


def _field_numbers(element: dict, fields: Any) -> None:
    """Bound every number a spec declares (strings included), nested objects too."""
    for field in fields:
        if field.name not in element:
            continue
        value = element[field.name]
        if field.kind in ("number", "integer"):
            if (number := _number(value)) is not None:
                _check_number(field.name, number)
        elif field.kind == "object" and isinstance(value, dict):
            _field_numbers(value, field.fields)
        elif field.kind == "array" and field.items == "object" and isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _field_numbers(item, field.fields)


def _get(element: dict, spec: Any, name: str) -> float:
    """A number of an element, or the spec's default."""
    number = _number(element.get(name))
    if number is not None:
        return number
    field = spec.field(name)
    default = _number(field.default) if field is not None and field.default is not UNSET else None
    return default if default is not None else 0.0


def _check_surface(element: dict, spec: Any) -> None:
    """Codes draw a surface whose size follows their options and data."""
    kind = spec.name
    if kind == "qrcode":
        side = (177 + 2 * max(_get(element, spec, "border"), 0)) * _get(element, spec, "boxsize")
        if side > MAX_UNTRUSTED_EXTENT:
            raise ValueError("qrcode boxsize and border make it over 4096 px")
    elif kind == "datamatrix":
        if 150 * _get(element, spec, "boxsize") > MAX_UNTRUSTED_EXTENT:
            raise ValueError("datamatrix boxsize makes it over 4096 px")
    elif kind == "barcode":
        dpi = _get(element, spec, "dpi") or 300
        modules = 11 * len(str(element.get("data", ""))) + 35
        width_mm = modules * _get(element, spec, "module_width") + 2 * _get(
            element, spec, "quiet_zone"
        )
        height_mm = (
            _get(element, spec, "module_height")
            + _get(element, spec, "text_distance")
            + _get(element, spec, "font_size")
        )
        if max(width_mm, height_mm) * dpi / 25.4 > MAX_UNTRUSTED_EXTENT:
            raise ValueError("barcode options make it over 4096 px")


class _Budget:
    """What a payload has used so far."""

    def __init__(self) -> None:
        self.elements = 0
        self.nodes = 0
        self.plot_entities: set[str] = set()


def _walk(node: Any, budget: _Budget, depth: int, decode: bool) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("payload is nested too deeply")
    budget.nodes += 1
    if budget.nodes > MAX_NODES:
        raise ValueError(f"payload has more than {MAX_NODES} values")
    if isinstance(node, list):
        for item in node:
            _walk(item, budget, depth + 1, decode)
        return
    if not isinstance(node, dict):
        return
    spec = None
    if "type" in node:
        budget.elements += 1
        if budget.elements > MAX_ELEMENTS:
            raise ValueError(f"payload has more than {MAX_ELEMENTS} elements")
        kind = str(node["type"]).lower()
        spec = get_spec(kind)
        if kind == "dlimg":
            validate_dlimg_url(node.get("url"), decode=decode)
        if kind == "plot" and isinstance(node.get("data"), list):
            for series in node["data"]:
                if isinstance(series, dict):
                    budget.plot_entities.add(str(series.get("entity", "")))
            if len(budget.plot_entities) > MAX_PLOT_ENTITIES:
                raise ValueError(f"plots may read at most {MAX_PLOT_ENTITIES} entities")
    if spec is not None:
        _field_numbers(node, spec.fields)
        _check_surface(node, spec)
    for key, value in node.items():
        number = _number(value) if not isinstance(value, str) else None
        if number is not None and key not in _FREE_KEYS:
            _check_number(str(key), number)
        elif isinstance(value, dict | list):
            _walk(value, budget, depth + 1, decode)


def validate_untrusted_payload(payload: Any, decode: bool = True) -> None:
    """Check a payload a language model wrote (ValueError).

    Every `dlimg` URL (nested containers included), that no element asks for a
    huge surface (numbers are read as imagespec reads them, numeric strings
    too), how many elements and values there are, and how much recorder
    history `plot` may read. With `decode` an inline image is decoded far
    enough to check its size, which takes time: call it off the event loop.
    """
    _walk(payload, _Budget(), 0, decode)
