"""The local proxy (`vkm serve --proxy`): forwards model requests to the gateway with a fresh key and the labels.

A tool that knows nothing about vkm sets its base URL to ``http://127.0.0.1:PORT/<api>`` (one prefix per wire
protocol, such as ``openai-chat``) and the proxy key as its API key. Labels come from ``X-Vkm-Label`` headers
(``KEY=VALUE``, comma-separated), then from the folder in ``X-Vkm-Directory`` or the folder the proxy started in.
Nothing is forwarded while a required label has no value, and only model requests are forwarded: the gateway may
offer more to the user's key, such as managing keys, than a tool should reach.
"""

import hmac
import json
import re
import secrets
import sys
import threading
import time
from http.client import HTTPException
from pathlib import Path
from typing import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, unquote
from urllib.request import Request, build_opener

from .adapters import Api, Credential
from .errors import CredentialError
from .integrations.common import attribution_headers
from .profiles import ProfileStore, atomic_write_text
from .repositories import find_checkout
from .service import Service
from .transport import NoRedirects

KEY_FILE = "proxy.key"
PROXY_PORT = 47474
LABEL_HEADER = "x-vkm-label"
DIRECTORY_HEADER = "x-vkm-directory"
PREFIXES = {api.value: api for api in Api}
MAX_BODY = 64 * 1024 * 1024
TIMEOUT_SECONDS = 600
_CHUNK = 65536
SERVICE_SECONDS = 30  # How long the label rules are reused before they are read again.
_OPENAI = ("chat/completions", "completions", "responses", "embeddings", "images", "audio", "moderations")
# The model requests of each wire protocol, below its base URL: these paths and what is below them.
PATHS = {Api.ANTHROPIC_MESSAGES: ("v1/messages",), Api.OPENAI_CHAT: _OPENAI, Api.OPENAI_RESPONSES: _OPENAI}
# The model list, which can only be read.
MODELS = {Api.ANTHROPIC_MESSAGES: "v1/models", Api.OPENAI_CHAT: "models", Api.OPENAI_RESPONSES: "models"}
# Headers that belong to one connection, or that the proxy sets itself.
_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length", "authorization", "cookie",
})


class ProxyError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def proxy_key(store: ProfileStore) -> str:
    """The proxy's API key: made once and kept in the configuration folder, readable only by the user."""
    path = store.home / KEY_FILE
    try:
        key = path.read_text(encoding="utf-8").strip()
        if key:
            return key
    except OSError:
        pass
    key = "vkm-" + secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, key + "\n", permissions=0o600)
    return key


def request_labels(values: list[str]) -> dict[str, str]:
    """``X-Vkm-Label`` headers: ``KEY=VALUE`` items, comma-separated or repeated; ``KEY=`` is "no value"."""
    labels: dict[str, str] = {}
    for item in (part.strip() for value in values for part in value.split(",")):
        if not item:
            continue
        key, separator, value = item.partition("=")
        if not separator:
            raise ProxyError(400, f"Use {LABEL_HEADER}: KEY=VALUE, not {json.dumps(item[:80])}.")
        if key.strip() in labels:
            raise ProxyError(400, f"Label '{key.strip()}' is given more than once.")
        labels[key.strip()] = value.strip()
    return labels


def check_path(method: str, api: Api, path: str) -> None:
    """Refuse anything but a model request; ``path`` is what follows the prefix, as the client sent it."""
    decoded = path
    for _ in range(3):
        decoded = unquote(decoded)
    parts = re.split(r"[/\\]", decoded)
    # A path that is still encoded, or has empty or dot segments, could mean another one to the gateway.
    clean = unquote(decoded) == decoded and not any(part in ("", ".", "..") for part in parts)
    if clean and _below(decoded, MODELS[api]):
        if method not in ("GET", "HEAD"):
            raise ProxyError(405, "The proxy only reads the model list.")
    elif not clean or not any(_below(decoded, allowed) for allowed in PATHS[api]):
        raise ProxyError(
            404, f"The proxy forwards only model requests; below /{api.value} these are: {', '.join((*PATHS[api], MODELS[api]))}.",
        )


def _below(path: str, allowed: str) -> bool:
    return path == allowed or path.startswith(allowed + "/")


class Proxy:
    """Resolves the labels of each request and forwards it with the profile's current credential."""

    def __init__(
        self, store: ProfileStore, directory: Path, key: str, *, profile: str | None = None,
        labels: Mapping[str, str] | None = None, services: Callable[..., Service] = Service,
        opener=None, clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.directory = directory
        self.key = key
        self.profile = profile
        self.labels = dict(labels or {})
        self.services = services
        self.opener = opener or build_opener(NoRedirects())
        self.clock = clock
        self._credential: Credential | None = None
        self._account: str | None = None
        self._renew_at = 0.0
        self._service: Service | None = None
        self._loaded_at = 0.0
        self._lock = threading.Lock()

    def authorized(self, headers) -> bool:
        """The client sends the proxy key as its API key, in ``Authorization: Bearer`` or ``x-api-key``."""
        scheme, _, bearer = (headers.get("Authorization") or "").partition(" ")
        for given in (bearer.strip() if scheme.lower() == "bearer" else "", (headers.get("x-api-key") or "").strip()):
            if given and hmac.compare_digest(given.encode(), self.key.encode()):
                return True
        return False

    def service(self) -> Service:
        """The profile's service with its label rules, reused for ``SERVICE_SECONDS`` while the profile is unchanged."""
        current = self.services(self.store, self.profile, notify=lambda message: None)
        with self._lock:
            cached = self._service
            if cached is not None and 0 <= self.clock() - self._loaded_at < SERVICE_SECONDS and cached.profile == current.profile:
                return cached
        current.labels  # Loaded before other requests share it.
        with self._lock:
            self._service, self._loaded_at = current, self.clock()
        return current

    def credential(self, service: Service) -> Credential:
        """The profile's credential, reused until a minute before it expires (and at most four minutes).

        Never reused for another profile, gateway or sign-in: the default profile may change while the proxy runs.
        """
        with self._lock:
            now = self.clock()
            cached = self._credential
            if cached is None or now >= self._renew_at or self._account != service.profile.account:
                cached = service.credential()
                expiry = cached.expires_at if cached.expires_at is not None else now + 240
                self._renew_at = min(expiry - 60, now + 240)
                self._credential, self._account = cached, service.profile.account
            return cached

    def prepare(self, method: str, path: str, query: str, headers, body: bytes | None) -> Request:
        """The gateway request for one client request; raises ProxyError or CredentialError when it must not go out."""
        prefix, _, rest = path.lstrip("/").partition("/")
        api = PREFIXES[prefix]
        if any(not 33 <= ord(char) <= 126 for char in path + query):
            raise ProxyError(400, "The request address must be percent-encoded.")
        check_path(method, api, rest)
        service = self.service()
        directory = self._directory(headers.get(DIRECTORY_HEADER))
        explicit = {**self.labels, **request_labels(headers.get_all(LABEL_HEADER) or [])}
        checked = service.explicit(explicit, "explicit")
        attribution = service.resolve(directory, find_checkout(directory), checked)
        integration = service.integration()
        label_headers = attribution_headers(integration, attribution)  # Raises while required labels are missing.
        token = self.credential(service).secret
        drop = {name.lower() for name in service.labels.header_names()} | _HOP
        repeated: dict[str, list[str]] = {}
        for name, value in headers.items():
            name = name.lower()
            if name not in drop and not name.startswith("x-vkm-") and not name.endswith("api-key"):
                repeated.setdefault(name, []).append(value)
        # A header sent more than once, such as a list of beta features, means the same as one with all values.
        forwarded = {name: ", ".join(values) for name, values in repeated.items()}
        forwarded.update(label_headers)
        forwarded["Authorization"] = "Bearer " + token
        forwarded["x-api-key"] = token
        url = service.gateway.endpoint(api).rstrip("/") + "/" + rest + (f"?{query}" if query else "")
        return Request(url, data=body, headers=forwarded, method=method)

    def _directory(self, given: str | None) -> Path:
        if not given:
            return self.directory
        try:
            path = Path(given).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            raise ProxyError(400, f"Cannot resolve {DIRECTORY_HEADER}.") from None
        if not path.is_dir():
            raise ProxyError(400, f"{DIRECTORY_HEADER} is not a folder: {path}")
        return path

    def handle(self, handler, method: str, target: SplitResult) -> None:
        """Answer one request on ``handler`` (a BaseHTTPRequestHandler), streaming the gateway's response."""
        try:
            if handler.headers.get("Origin") is not None:
                raise ProxyError(403, "The proxy does not answer websites.")
            if not self.authorized(handler.headers):
                raise ProxyError(401, f"Send the proxy key from {KEY_FILE} as the API key.")
            body = self._body(handler) if method not in ("GET", "HEAD") else None
            if method == "DELETE":
                body = body or None  # A DELETE usually has no body, and then no content type.
            request = self.prepare(method, target.path, target.query, handler.headers, body)
        except ProxyError as error:
            _error(handler, error.status, str(error))
            return
        except CredentialError as error:
            _error(handler, 400, str(error))
            return
        try:
            response = self.opener.open(request, timeout=TIMEOUT_SECONDS)
        except HTTPError as error:
            if 300 <= error.code < 400:
                error.close()
                _error(handler, 502, "The gateway redirected; vkm does not follow redirects.")
                return
            response = error  # An error status from the gateway: pass its answer on.
        except (URLError, OSError, HTTPException):
            _error(handler, 502, "Cannot reach the gateway; check connectivity and trusted TLS certificates.")
            return
        with response:
            _relay(handler, response, method)

    @staticmethod
    def _body(handler) -> bytes:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except ValueError:
            raise ProxyError(400, "Invalid Content-Length.") from None
        if handler.headers.get("Transfer-Encoding"):
            raise ProxyError(411, "Send the request body with a Content-Length.")
        if not 0 <= length <= MAX_BODY:
            raise ProxyError(413, "The request body is too large.")
        return handler.rfile.read(length)


def _relay(handler, response, method: str) -> None:
    """Pass status, headers and body on as they arrive, so streamed answers are not held back.

    An answer without a length is sent in chunks: when the gateway breaks it off, the last chunk is missing and
    the client reports an incomplete answer instead of showing it as finished.
    """
    source = response.fp if isinstance(response, HTTPError) else response  # The response an error status wraps.
    status = response.code if isinstance(response, HTTPError) else response.status
    empty = method == "HEAD" or status in (204, 304)
    sized = "Content-Length" in response.headers and "Transfer-Encoding" not in response.headers
    chunked = not empty and not sized and handler.request_version != "HTTP/1.0"
    handler.send_response(status)
    for name, value in response.headers.items():
        if name.lower() not in _HOP or (name.lower() == "content-length" and sized):
            handler.send_header(name, value)
    if chunked:
        handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Connection", "close")
    handler.end_headers()
    if empty:
        return
    while True:
        try:
            data = source.read1(_CHUNK)  # What has arrived, without waiting for a full chunk.
            broken = not data and sized and source.length
        except (OSError, HTTPException):
            broken = True
        if broken:
            print("vkm serve: the gateway broke off its answer; the tool gets an incomplete one.", file=sys.stderr)
            return
        if chunked:
            handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")  # An empty chunk is the last one.
        else:
            handler.wfile.write(data)
        handler.wfile.flush()
        if not data:
            return


def _error(handler, status: int, message: str) -> None:
    """An error both OpenAI and Anthropic clients show: ``{"error": {"message", "type"}}``."""
    body = json.dumps({"type": "error", "error": {"type": "vkm_error", "message": message}}).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)
