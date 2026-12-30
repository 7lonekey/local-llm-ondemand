"""OpenAI-compatible HTTP proxy server with lazy backend startup and SSE streaming support."""

from __future__ import annotations

from contextlib import suppress
import hmac
from http import HTTPStatus
from http.client import HTTPException, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import select
import socket
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote
from urllib.request import Request, urlopen

from .backends import ModelBackendSpec, normalize_v1_url
from .dashboard import DASHBOARD
from .lifecycle import BackendManager

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})


def _watch_disconnect(
    client: socket.socket,
    raw_sock: socket.socket | None,
    done: threading.Event,
    disconnected: threading.Event,
) -> None:
    """Interrupt a blocked SSE read if the client leaves between events."""
    while not done.wait(0.2):
        try:
            readable, _, errored = select.select([client], [], [client], 0)
            if not readable and not errored:
                continue
            if not errored and client.recv(1, socket.MSG_PEEK):
                return
        except OSError:
            pass
        disconnected.set()
        if raw_sock is not None:
            with suppress(OSError):
                raw_sock.shutdown(socket.SHUT_RDWR)
            # On Windows Winsock, shutdown() alone does not unblock a peer-stalled recv(),
            # and socket.close() is deferred while SocketIO holds _io_refs > 0.
            real_close = getattr(raw_sock, "_real_close", None)
            with suppress(OSError):
                if callable(real_close):
                    real_close()
                else:
                    raw_sock.close()
        return


def _model_info(spec: ModelBackendSpec) -> dict[str, Any]:
    return {
        "id": spec.model_id,
        "aliases": list(spec.aliases),
        "object": "model",
        "created": int(time.time()),
        "owned_by": spec.provider,
        "max_context": spec.max_context,
    }


def _make_handler(manager: BackendManager, *, cors: bool, api_key: str | None) -> type[BaseHTTPRequestHandler]:
    class OnDemandProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def end_headers(self) -> None:
            if cors:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, *")
            super().end_headers()

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Allow", "GET, POST, OPTIONS")
            self.end_headers()

        def _authorized(self) -> bool:
            if api_key is None:
                return True
            values = self.headers.get_all("Authorization", [])
            if len(values) == 1:
                scheme, _, value = values[0].partition(" ")
                if scheme.lower() == "bearer" and value.isascii() and hmac.compare_digest(value.strip(), api_key):
                    return True
            # A rejected POST can still have an unread request body.
            self.close_connection = True
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": {"message": "Invalid or missing Bearer key"}})
            return False

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if status == HTTPStatus.UNAUTHORIZED:
                self.send_header("WWW-Authenticate", "Bearer")
                self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(DASHBOARD)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                                 "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                                 "form-action 'none'; base-uri 'none'")
                self.end_headers()
                self.wfile.write(DASHBOARD)
                return
            if not self._authorized():
                return
            if path in {"/health", "/admin/status"}:
                self._send_json(HTTPStatus.OK, {"status": "ok", **manager.status_snapshot()})
                return
            if path in {"/v1/models", "/models"}:
                data = [_model_info(spec) for spec in manager.list_models()]
                self._send_json(HTTPStatus.OK, {"object": "list", "data": data})
                return
            if path.startswith("/v1/models/"):
                model_id = unquote(path.removeprefix("/v1/models/"))
                spec = manager.resolve_spec(model_id) if model_id else None
                if spec is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": "Unknown model"}})
                else:
                    self._send_json(HTTPStatus.OK, _model_info(spec))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": f"Not found: {path}"}})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                return
            path = self.path.split("?", 1)[0]
            try:
                length = int(self.headers.get("Content-Length") or "0")
                if length < 0:
                    raise ValueError
            except ValueError:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Invalid Content-Length"}})
                return
            body = self.rfile.read(length) if length > 0 else b""

            if path == "/admin/reload":
                try:
                    specs = manager.reload()
                except (ValueError, TypeError, OSError, OverflowError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Invalid backend configuration"}})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": {"message": str(exc)}})
                    return
                self._send_json(HTTPStatus.OK, {"status": "ok", "models": [s.model_id for s in specs]})
                return

            if path not in {"/admin/unload", "/admin/preload", "/v1/chat/completions",
                            "/v1/completions", "/v1/responses", "/v1/embeddings"}:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": f"Unsupported endpoint: {path}"}})
                return

            try:
                parsed_body = json.loads(body or b"{}")
                if not isinstance(parsed_body, dict):
                    raise ValueError
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Expected a JSON object"}})
                return
            if path == "/admin/unload":
                target_key = parsed_body.get("backend_key")
                if parsed_body and (not isinstance(target_key, str) or not target_key.strip()):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Expected a backend_key"}})
                    return
                stopped = manager.unload(target_key)
                self._send_json(HTTPStatus.OK, {"status": "ok", "stopped": stopped})
                return

            model_id = parsed_body.get("model")
            if model_id is not None and not isinstance(model_id, str):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Expected a model name"}})
                return
            model_id = (model_id or "").strip() or None

            try:
                if path == "/admin/preload":
                    if not model_id:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": {"message": "Missing model"}})
                        return
                    spec = manager.ensure_ready(model_id)
                    self._send_json(HTTPStatus.OK, {
                        "status": "ok", "model": spec.model_id, "backend_key": spec.resolved_backend_key,
                    })
                    return
                spec = manager.acquire_request(model_id)
            except KeyError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": {"message": str(exc)}})
                return
            except (RuntimeError, TimeoutError) as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": {"message": str(exc)}})
                return

            try:
                upstream_model = spec.upstream_model or spec.model_id
                if parsed_body.get("model") != upstream_model:
                    parsed_body["model"] = upstream_model
                    body = json.dumps(parsed_body).encode("utf-8")
                suffix = path[3:] if path.startswith("/v1") else path
                upstream_url = f"{normalize_v1_url(spec.base_url)}{suffix}"
                forward_headers = {
                    k: v for k, v in self.headers.items() if k.lower() not in _HOP_BY_HOP
                    and not (api_key is not None and k.lower() == "authorization")
                }
                forward_headers.setdefault("Content-Type", "application/json")
                req = Request(upstream_url, data=body, headers=forward_headers, method="POST")
                try:
                    resp = urlopen(req, timeout=600)  # noqa: S310 - local backend
                except HTTPError as err:
                    manager.record_error(spec, f"Upstream HTTP {err.code}")
                    resp = err
                except (URLError, OSError, HTTPException) as err:
                    message = f"Upstream error for {spec.model_id}: {type(err).__name__}"
                    manager.record_error(spec, message)
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": {"message": message}},
                    )
                    return
                with resp:
                    self._relay_response(resp.status, resp.headers, resp)
            except (ConnectionError, IncompleteRead, TimeoutError):
                # A partial response cannot be followed by a second HTTP status.
                self.close_connection = True
            finally:
                manager.release_request(spec)

        def _relay_response(self, status: int, headers: Any, stream: Any) -> None:
            content_type = str(headers.get("Content-Type") or "application/octet-stream")
            is_sse = "text/event-stream" in content_type.lower()
            if is_sse:
                self.close_connection = True
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                raw_sock = getattr(getattr(getattr(stream, "fp", None), "raw", None), "_sock", None)
                disconnected = threading.Event()
                done = threading.Event()
                watcher = threading.Thread(
                    target=_watch_disconnect,
                    args=(self.connection, raw_sock, done, disconnected),
                    daemon=True,
                )
                watcher.start()
                try:
                    while chunk := stream.read1(8192):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    if not disconnected.is_set():
                        raise
                finally:
                    done.set()
                    watcher.join()
                return

            payload = stream.read()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return OnDemandProxyHandler


def create_server(
    host: str, port: int, manager: BackendManager, *, cors: bool = False, api_key: str | None = None,
) -> ThreadingHTTPServer:
    """Create a multi-threaded HTTP server bound to `(host, port)`."""

    if api_key is not None and (not api_key or not api_key.isascii()):
        raise ValueError("Expected a non-empty ASCII key")
    server = ThreadingHTTPServer((host, port), _make_handler(manager, cors=cors, api_key=api_key))
    server.daemon_threads = True
    return server
