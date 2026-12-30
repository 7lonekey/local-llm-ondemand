"""End-to-end tests for local-llm-ondemand proxy and backend lifecycle manager."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from local_llm_ondemand.backends import ModelBackendSpec, load_custom_backends
from local_llm_ondemand.lifecycle import BackendManager, is_backend_healthy, tcp_open
from local_llm_ondemand.proxy import create_server

_MOCK_BACKEND_SCRIPT = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

port = int(sys.argv[1])
model_id = sys.argv[2]
delay_ready = float(sys.argv[3])
started = time.monotonic()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return
    def do_GET(self):
        if self.path == "/health":
            ready = (time.monotonic() - started) >= delay_ready
            payload = {"status": "ok", "load": {"percent": 100}} if ready else {"status": "loading", "load": {"percent": 40}}
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if self.path == "/v1/models":
            raw = json.dumps({"object": "list", "data": [{"id": model_id}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or "0")
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        if body.get("reject"):
            self.send_error(422)
            return
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if body.get("pause"):
                self.wfile.write(b"data: first\n\n")
                self.wfile.flush()
                resume = Path(__file__).with_name("resume")
                deadline = time.monotonic() + 10
                while not resume.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
            if body.get("continuous"):
                try:
                    for _ in range(500):
                        self.wfile.write(b"data: first\n\n")
                        self.wfile.flush()
                        time.sleep(0.02)
                except ConnectionError:
                    return
            for chunk in (
                {"choices": [{"delta": {"content": "hello "}}]},
                {"choices": [{"delta": {"content": model_id}}]},
            ):
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        raw = json.dumps({
            "id": "chatcmpl-mock",
            "model": model_id,
            "pid": os.getpid(),
            "received": body,
            "has_authorization": "Authorization" in self.headers,
            "has_proxy_env": "ONDEMAND_TEST_KEY" in os.environ,
            "choices": [{"message": {"role": "assistant", "content": f"reply:{model_id}"}}],
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _request(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method, headers=headers or {})
    if data:
        request.add_header("Content-Type", "application/json")
    try:
        response = urlopen(request, timeout=10)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


class OnDemandProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._config = Path(self._tmp.name) / "backends.json"
        self._mock_script = Path(self._tmp.name) / "mock_backend.py"
        self._mock_script.write_text(_MOCK_BACKEND_SCRIPT, encoding="utf-8")

    def _serve(self, manager: BackendManager) -> str:
        server = create_server("127.0.0.1", 0, manager)
        self._handler_error = Mock()
        server.handle_error = self._handler_error
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(self._handler_error.assert_not_called)
        self.addCleanup(manager.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def _serve_config(self, *entries: dict) -> str:
        self._config.write_text(json.dumps({"backends": entries}), encoding="utf-8")
        load = partial(load_custom_backends, self._config, strict=True)
        return self._serve(BackendManager(load(), spec_loader=load, idle_timeout_sec=0, poll_interval_sec=0.05))

    def _assert_post_error(self, url: str, code: int, **payload) -> None:
        with self.assertRaises(HTTPError) as error:
            _http_json(url, method="POST", payload=payload)
        with error.exception as response:
            self.assertEqual(response.code, code)

    def _wait_for(self, predicate, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.025)
        self.fail("Timed out waiting for backend state change")

    def _stream(self, url: str, model: str, **options):
        body = json.dumps({"model": model, "stream": True, **options}).encode()
        return urlopen(Request(url + "/v1/chat/completions", data=body), timeout=5)

    def _make_spec(self, model_id: str, port: int, delay_ready: float = 0.2) -> ModelBackendSpec:
        return ModelBackendSpec(
            model_id=model_id,
            display_name=model_id,
            provider="mock",
            base_url=f"http://127.0.0.1:{port}/v1",
            command=(sys.executable, str(self._mock_script), str(port), model_id, str(delay_ready)),
            max_context=131_072,
            startup_timeout_sec=15.0,
            backend_key=f"mock:{model_id}:{port}",
        )

    def test_model_detail_and_dashboard_do_not_start_backend(self) -> None:
        spec = replace(self._make_spec("org/模型 A", _free_port()), aliases=("quick",))
        manager = BackendManager([spec], idle_timeout_sec=0)
        url = self._serve(manager)
        status, headers, html = _request(url + "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertIn("no-store", headers["Cache-Control"])
        page = html.decode()
        for text in ("模型控制台", "立即卸载", "预热", "重载配置", "idle_seconds",
                     "/admin/status", "/admin/reload", "/admin/preload", "/admin/unload"):
            self.assertIn(text, page)
        self.assertNotIn(spec.model_id, page)
        for storage in ("localStorage", "sessionStorage", "document.cookie", "innerHTML"):
            self.assertNotIn(storage, page)
        status, headers, _ = _request(url + "/v1/models", "OPTIONS", headers={"Origin": "https://example.org"})
        self.assertEqual(status, 204)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        for model in (quote(spec.model_id, safe=""), "quick"):
            status, headers, body = _request(url + "/v1/models/" + model + "?detail=1")
            self.assertEqual(status, 200)
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            detail = json.loads(body)
            self.assertEqual(detail["id"], spec.model_id)
            self.assertEqual(detail["object"], "model")
            self.assertEqual(detail["owned_by"], "mock")
            self.assertEqual(detail["aliases"], ["quick"])
        for name in ("", "missing"):
            self.assertEqual(_request(url + "/v1/models/" + name)[0], 404)
        self.assertEqual(manager.status_snapshot()["managed_processes"], {})
        self.assertFalse(tcp_open(spec.base_url))

    def test_preload_waits_for_ready_and_does_not_count_as_inference(self) -> None:
        spec = replace(self._make_spec("warm", _free_port()), aliases=("short",))
        manager = BackendManager([spec], idle_timeout_sec=30, poll_interval_sec=0.05)
        url = self._serve(manager)
        preload = url + "/admin/preload"
        for invalid in ({}, {"model": " "}, {"model": 42}):
            self._assert_post_error(preload, 400, **invalid)
        self._assert_post_error(preload, 404, model="missing")
        self.assertEqual(manager.status_snapshot()["managed_processes"], {})
        key = spec.resolved_backend_key
        with patch.object(manager, "_spawn", wraps=manager._spawn) as spawn:
            for name in ("short", "warm"):
                status, result = _http_json(preload, method="POST", payload={"model": name})
                self.assertEqual(status, 200)
                self.assertEqual(result, {"status": "ok", "model": "warm", "backend_key": key})
                self.assertTrue(is_backend_healthy(spec.base_url))
            snapshot = _http_json(url + "/admin/status")[1]
            process = snapshot["managed_processes"][key]
            self.assertEqual((process["in_flight"], process["request_count"]), (0, 0))
            self.assertGreaterEqual(process["last_startup_sec"], 0.2)
            self.assertLess(process["idle_seconds"], snapshot["idle_timeout_sec"])
            _, result = _http_json(url + "/v1/responses", method="POST", payload={"model": "short"})
            self.assertEqual(result["pid"], process["pid"])
            spawn.assert_called_once_with(spec)
        self._assert_post_error(url + "/admin/unload", 400, backend_key="")
        self._wait_for(lambda: manager.status_snapshot()["backend_stats"][key]["in_flight"] == 0)
        _, result = _http_json(url + "/admin/unload", method="POST", payload={"backend_key": key})
        self.assertEqual(result["stopped"], [key])

    def test_preload_does_not_take_a_busy_exclusive_slot(self) -> None:
        active = self._make_spec("active", _free_port(), delay_ready=0.05)
        other = self._make_spec("other", _free_port(), delay_ready=0.05)
        manager = BackendManager([active, other], idle_timeout_sec=0, poll_interval_sec=0.05)
        url = self._serve(manager)
        with self._stream(url, "active", pause=True) as stream:
            self.assertEqual(stream.readline(), b"data: first\n")
            self._assert_post_error(url + "/admin/preload", 503, model="other")
            self.assertFalse(tcp_open(other.base_url))
            self._mock_script.with_name("resume").touch()
            self.assertIn(b"[DONE]", stream.read())
        code, _ = _http_json(url + "/admin/preload", method="POST", payload={"model": "other"})
        self.assertEqual(code, 200)
        self.assertFalse(is_backend_healthy(active.base_url))
        self.assertTrue(is_backend_healthy(other.base_url))

    def test_preload_respects_disabled_autostart(self) -> None:
        spec = self._make_spec("manual", _free_port())
        manager = BackendManager([spec], autostart=False, idle_timeout_sec=0)
        url = self._serve(manager)
        self._assert_post_error(url + "/admin/preload", 503, model="manual")
        stats = manager.status_snapshot()["backend_stats"][spec.resolved_backend_key]
        self.assertEqual((stats["request_count"], stats["in_flight"]), (0, 0))
        self.assertIn("disabled", stats["last_error"])
        self.assertFalse(tcp_open(spec.base_url))

    def test_cli_rejects_missing_or_empty_auth_environment(self) -> None:
        env = os.environ.copy()
        env.pop("ONDEMAND_TEST_KEY", None)
        command = [sys.executable, "-m", "local_llm_ondemand.cli", "--no-auto-discover",
                   "--port", "0", "--api-key-env", "ONDEMAND_TEST_KEY"]
        for variables in (env, dict(env, ONDEMAND_TEST_KEY="")):
            result = subprocess.run(command, env=variables, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"--api-key-env", result.stderr)

    def test_cli_auth_cors_and_isolation_from_backend(self) -> None:
        spec = self._make_spec("protected", _free_port(), delay_ready=0.05)
        self._config.write_text(json.dumps({"backends": [{
            "model_id": spec.model_id, "base_url": spec.base_url, "command": spec.command,
            "backend_key": spec.resolved_backend_key,
        }]}), encoding="utf-8")
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        ephemeral = secrets.token_urlsafe(32)
        env = dict(os.environ, ONDEMAND_TEST_KEY=ephemeral)
        command = [sys.executable, "-m", "local_llm_ondemand.cli", "--config", str(self._config),
                   "--port", str(port), "--no-auto-discover", "--cors", "--api-key-env", "ONDEMAND_TEST_KEY"]
        auth = {"Authorization": "Bearer " + ephemeral}

        def call(path, method="GET", payload=None, headers=None):
            code, response_headers, raw = _request(url + path, method, payload, headers)
            self.assertFalse(ephemeral.encode() in raw or ephemeral in str(response_headers))
            self.assertEqual(response_headers["Access-Control-Allow-Origin"], "*")
            return code, response_headers, raw

        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proxy:
            try:
                self._wait_for(lambda: tcp_open(url), timeout=5)
                code, _, shell = call("/")
                self.assertEqual(code, 200)
                self.assertNotIn(spec.model_id.encode(), shell)
                code, headers, body = call("/admin/preload", "OPTIONS", headers={
                    "Origin": "https://example.org", "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization, content-type",
                })
                self.assertEqual((code, body), (204, b""))
                self.assertIn("POST", headers["Access-Control-Allow-Methods"])
                self.assertIn("Authorization", headers["Access-Control-Allow-Headers"])
                self.assertIn("Content-Type", headers["Access-Control-Allow-Headers"])
                for path in ("/health", "/v1/models", "/v1/models/protected", "/admin/status"):
                    code, headers, _ = call(path)
                    self.assertEqual(code, 401)
                    self.assertEqual(headers["WWW-Authenticate"], "Bearer")
                    self.assertEqual(call(path, headers=auth)[0], 200)
                for path in ("/admin/preload", "/admin/unload", "/admin/reload", "/v1/responses"):
                    for invalid in ({}, {"Authorization": "Bearer " + secrets.token_urlsafe(16)}):
                        self.assertEqual(call(path, "POST", {"model": spec.model_id}, invalid)[0], 401)
                self.assertFalse(tcp_open(spec.base_url))
                self.assertEqual(call("/admin/reload", "POST", {}, auth)[0], 200)
                payload = {"model": spec.model_id}
                self.assertEqual(call("/admin/preload", "POST", payload, auth)[0], 200)
                code, _, raw = call("/v1/responses", "POST", payload, auth)
                self.assertEqual(code, 200)
                self.assertFalse(json.loads(raw)["has_authorization"])
                self.assertFalse(json.loads(raw)["has_proxy_env"])
                code, _, raw = call("/v1/chat/completions", "POST", dict(payload, stream=True), auth)
                self.assertEqual(code, 200)
                self.assertIn(b"data: [DONE]", raw)
                stats = json.loads(call("/admin/status", headers=auth)[2])["backend_stats"][spec.resolved_backend_key]
                self.assertFalse(ephemeral.encode() in Path(stats["log_path"]).read_bytes())
            finally:
                try:
                    if tcp_open(url):
                        _request(url + "/admin/unload", "POST", {}, auth)
                finally:
                    proxy.terminate()
                    stdout, stderr = proxy.communicate(timeout=5)
        self.assertFalse(ephemeral.encode() in stdout + stderr)
        self.assertFalse(tcp_open(spec.base_url))

    def test_concurrent_cold_start_is_singleflight_and_stats_survive_unload(self) -> None:
        spec = self._make_spec("cold", _free_port(), delay_ready=0.45)
        key = spec.resolved_backend_key
        manager = BackendManager([spec], idle_timeout_sec=0, poll_interval_sec=0.05)
        url = self._serve(manager)
        workers = 6
        barrier = threading.Barrier(workers)

        def send():
            barrier.wait(timeout=5)
            return _http_json(url + "/v1/chat/completions", method="POST", payload={"model": "cold"})

        initial = _http_json(url + "/health")[1]["backend_stats"][key]
        self.assertEqual(initial["request_count"], 0)
        self.assertIsNone(initial["last_startup_sec"])
        with patch.object(manager, "_spawn", wraps=manager._spawn) as spawn:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                requests = [pool.submit(send) for _ in range(workers)]
                self._wait_for(lambda: manager.status_snapshot()["backend_stats"][key]["in_flight"] > 1)
                results = [future.result(timeout=10) for future in requests]
            spawn.assert_called_once_with(spec)

        self._wait_for(lambda: manager.status_snapshot()["backend_stats"][key]["in_flight"] == 0)
        for path in ("/health", "/admin/status"):
            status, snapshot = _http_json(url + path)
            self.assertEqual(status, 200)
            process = snapshot["managed_processes"][key]
            self.assertEqual([(code, reply["pid"]) for code, reply in results], [(200, process["pid"])] * workers)
            stats = snapshot["backend_stats"][key]
            self.assertEqual(stats["request_count"], workers)
            self.assertGreaterEqual(stats["last_startup_sec"], 0.45)
            self.assertIsNone(stats["last_error"])
            self.assertTrue(Path(stats["log_path"]).is_file())
            self.assertEqual(process["in_flight"], 0)
        self.assertEqual(manager.unload(), [key])
        self.assertEqual(_http_json(url + "/admin/status")[1]["backend_stats"][key], stats)

    def test_sse_client_disconnect_releases_busy_and_paused_streams(self) -> None:
        spec = self._make_spec("stream", _free_port(), delay_ready=0.05)
        key = spec.resolved_backend_key
        manager = BackendManager([spec], idle_timeout_sec=0, poll_interval_sec=0.05)
        url = self._serve(manager)

        def in_flight():
            return manager.status_snapshot()["managed_processes"][key]["in_flight"]

        for mode in ("continuous", "pause"):
            with self.subTest(mode=mode):
                with self._stream(url, "stream", **{mode: True}) as response:
                    self.assertEqual(response.readline(), b"data: first\n")
                    self.assertEqual(in_flight(), 1)
                    self.assertEqual(manager.unload(), [])
                self._wait_for(lambda: in_flight() == 0)
                self.assertIsNone(manager.status_snapshot()["backend_stats"][key]["last_error"])
        self.assertEqual(manager.unload(), [key])
        self.assertFalse(is_backend_healthy(spec.base_url))

    def test_aliases_default_model_and_atomic_reload(self) -> None:
        spec = self._make_spec("public", _free_port(), delay_ready=0.05)
        key = spec.resolved_backend_key
        entry = {
            "model_id": spec.model_id, "base_url": spec.base_url, "backend_key": key,
            "command": spec.command, "aliases": ["short", "another"], "upstream_model": "private-model",
        }
        url = self._serve_config(entry)
        models = _http_json(url + "/v1/models")[1]["data"]
        self.assertEqual([m["id"] for m in models], ["public"])
        self.assertEqual(models[0]["aliases"], ["short", "another"])
        self.assertEqual(_http_json(url + "/health")[1]["managed_processes"], {})

        cases = (("chat/completions", "short"), ("completions", "public"), ("responses", "another"), ("embeddings", None))
        pids = set()
        for endpoint, name in cases:
            payload = {"input": "测试", "stream": False}
            if name:
                payload["model"] = name
            status, reply = _http_json(url + "/v1/" + endpoint, method="POST", payload=payload)
            self.assertEqual(status, 200)
            self.assertEqual(reply["received"], {**payload, "model": "private-model"})
            pids.add(reply["pid"])

        entry["aliases"] = ["fresh"]
        del entry["upstream_model"]
        self._config.write_text(json.dumps({"backends": [entry]}), encoding="utf-8")
        status, reload_result = _http_json(url + "/admin/reload", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(reload_result["models"], ["public"])
        self._assert_post_error(url + "/v1/responses", 404, model="short")

        conflict = dict(entry, model_id="other")
        for invalid in ("{", "{}", json.dumps({"backends": [entry, conflict]}),
                        json.dumps({"backends": [dict(entry, aliases="bad")]})):
            self._config.write_text(invalid, encoding="utf-8")
            self._assert_post_error(url + "/admin/reload", 400)
        _, reply = _http_json(url + "/v1/responses", method="POST", payload={"model": "fresh"})
        self.assertEqual(reply["received"]["model"], "public")
        self.assertEqual(pids, {reply["pid"]})
        self._assert_post_error(url + "/v1/responses", 422, model="public", reject=True)
        stats = _http_json(url + "/admin/status")[1]["backend_stats"][key]
        self.assertEqual(stats["request_count"], 6)
        self.assertIn("422", stats["last_error"])

    def test_reload_replaces_backend_after_active_stream_finishes(self) -> None:
        port = _free_port()
        old = self._make_spec("old", port, delay_ready=0.05)
        new = self._make_spec("new", port, delay_ready=0.05)

        def entry(spec):
            return {"model_id": spec.model_id, "base_url": spec.base_url, "command": spec.command, "backend_key": "gpu"}

        url = self._serve_config(entry(old))
        with self._stream(url, "old", pause=True) as stream:
            self.assertEqual(stream.readline(), b"data: first\n")
            self._config.write_text(json.dumps({"backends": [entry(new)]}), encoding="utf-8")
            _, reloaded = _http_json(url + "/admin/reload", method="POST", payload={})
            self.assertEqual(reloaded["models"], ["new"])
            self._assert_post_error(url + "/v1/responses", 404, model="old")
            self._assert_post_error(url + "/v1/responses", 503, model="new")
            active = _http_json(url + "/health")[1]["managed_processes"]["gpu"]
            self.assertEqual(active["in_flight"], 1)
            self._mock_script.with_name("resume").touch()
            rest = stream.read()
            self.assertIn(b'"content": "old"', rest)
            self.assertIn(b"data: [DONE]", rest)

        self._wait_for(lambda: not is_backend_healthy(old.base_url))
        _, reply = _http_json(url + "/v1/responses", method="POST", payload={"model": "new"})
        self.assertEqual(reply["model"], "new")
        self.assertNotEqual(reply["pid"], active["pid"])
        self._config.write_text('{"backends":[]}', encoding="utf-8")
        _http_json(url + "/admin/reload", method="POST")
        self.assertEqual(_http_json(url + "/health")[1]["managed_processes"], {})
        self.assertFalse(is_backend_healthy(new.base_url))

    def test_reload_during_cold_start_finishes_accepted_request(self) -> None:
        spec = self._make_spec("starting", _free_port(), delay_ready=0.6)
        manager = BackendManager(
            [spec], spec_loader=lambda: [], idle_timeout_sec=0.1, reaper_interval_sec=0.2, poll_interval_sec=0.05,
        )
        url = self._serve(manager)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(_http_json, url + "/v1/responses", method="POST", payload={"model": "starting"})
            self._wait_for(lambda: bool(manager.status_snapshot()["managed_processes"]))
            _, reloaded = _http_json(url + "/admin/reload", method="POST")
            self.assertEqual(reloaded["models"], [])
            self.assertFalse(pending.done())
            self.assertEqual(manager.unload(), [])
            status, reply = pending.result(timeout=5)
            self.assertEqual((status, reply["model"]), (200, "starting"))
        self._wait_for(lambda: not manager.status_snapshot()["managed_processes"])
        self._wait_for(lambda: not is_backend_healthy(spec.base_url))
        stats = manager.status_snapshot()["backend_stats"][spec.resolved_backend_key]
        self.assertEqual(stats["in_flight"], 0)
        self.assertEqual(stats["request_count"], 1)

    def test_failed_start_records_error_and_releases_request(self) -> None:
        spec = replace(self._make_spec("missing", _free_port()), command=(str(Path(self._tmp.name) / "missing"),))
        url = self._serve(BackendManager([spec], idle_timeout_sec=0))
        self._assert_post_error(url + "/v1/embeddings", 503, model="missing")
        snapshot = _http_json(url + "/admin/status")[1]
        self.assertEqual(snapshot["managed_processes"], {})
        stats = snapshot["backend_stats"][spec.resolved_backend_key]
        self.assertEqual(stats["request_count"], 1)
        self.assertEqual(stats["in_flight"], 0)
        self.assertIsNone(stats["last_startup_sec"])
        self.assertIn("Cannot launch", stats["last_error"])

    def test_cli_reload_rediscovers_custom_basalt_and_strata(self) -> None:
        basalt = self._config.with_name("basalt.json")
        strata = self._config.with_name("strata.json")

        def configure(version):
            custom = {"model_id": "custom-" + version, "base_url": "http://127.0.0.1:8081"}
            self._config.write_text(json.dumps({"backends": [custom]}), encoding="utf-8")
            basalt.write_text(json.dumps({"models": [{"alias": "basalt-" + version}]}), encoding="utf-8")
            strata.write_text(json.dumps({"model_name": "strata-" + version}), encoding="utf-8")

        env = dict(os.environ, ONDEMAND_BASALT_CONFIG=str(basalt), ONDEMAND_STRATA_CONFIG=str(strata),
                   ONDEMAND_BASALT_EXE=str(self._config.with_name("absent")),
                   ONDEMAND_STRATA_DIR=self._tmp.name)
        for flags, prefixes in (([], ["custom", "basalt", "strata"]), (["--no-auto-discover"], ["custom"])):
            with self.subTest(flags=flags):
                configure("first")
                port = _free_port()
                url = f"http://127.0.0.1:{port}"
                command = [sys.executable, "-m", "local_llm_ondemand.cli", "--config", str(self._config),
                           "--port", str(port), "--no-autostart", *flags]
                with subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL) as proxy:
                    try:
                        self._wait_for(lambda: is_backend_healthy(url))
                        initial = _http_json(url + "/v1/models")[1]["data"]
                        self.assertEqual([item["id"] for item in initial], [p + "-first" for p in prefixes])
                        configure("second")
                        _, changed = _http_json(url + "/admin/reload", method="POST")
                        self.assertEqual(changed["models"], [p + "-second" for p in prefixes])
                        snapshot = _http_json(url + "/admin/status")[1]
                        self.assertEqual([m["id"] for m in snapshot["models"]], changed["models"])
                        self.assertEqual(snapshot["managed_processes"], {})
                    finally:
                        proxy.terminate()

    def test_reload_and_shutdown_leave_external_backend_running(self) -> None:
        spec = self._make_spec("external", _free_port(), delay_ready=0.05)
        key = spec.resolved_backend_key
        with subprocess.Popen(spec.command) as external:
            try:
                self._wait_for(lambda: is_backend_healthy(spec.base_url))
                manager = BackendManager([spec], spec_loader=lambda: [], idle_timeout_sec=0)
                url = self._serve(manager)
                _, response = _http_json(url + "/v1/chat/completions", method="POST", payload={"model": "external"})
                self.assertEqual(response["pid"], external.pid)
                self.assertEqual(manager.status_snapshot()["managed_processes"], {})
                stats = _http_json(url + "/health")[1]["backend_stats"][key]
                self.assertEqual(stats["request_count"], 1)
                self.assertIsNone(stats["last_startup_sec"])
                self.assertIsNone(stats["log_path"])
                _http_json(url + "/admin/reload", method="POST")
                self.assertEqual(manager.list_models(), [])
                manager.shutdown()
                self.assertTrue(is_backend_healthy(spec.base_url))
            finally:
                external.terminate()

    def test_lazy_start_streaming_exclusive_slot_and_idle_unload(self) -> None:
        port_a = _free_port()
        port_b = _free_port()
        proxy_port = _free_port()
        spec_a = self._make_spec("model-a", port_a, delay_ready=0.25)
        spec_b = self._make_spec("model-b", port_b, delay_ready=0.1)

        manager = BackendManager(
            [spec_a, spec_b],
            idle_timeout_sec=1.2,
            autostart=True,
            exclusive_gpu_slot=True,
            poll_interval_sec=0.05,
            reaper_interval_sec=0.2,
        )
        server = create_server("127.0.0.1", proxy_port, manager)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Listing models must NOT start any backend.
            status, models_resp = _http_json(f"http://127.0.0.1:{proxy_port}/v1/models")
            self.assertEqual(status, 200)
            self.assertEqual([m["id"] for m in models_resp["data"]], ["model-a", "model-b"])
            self.assertEqual(manager.status_snapshot()["managed_processes"], {})

            # 2. First chat completion lazily starts model-a (waiting past loading state).
            status, chat_resp = _http_json(
                f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
                method="POST",
                payload={"model": "model-a", "messages": [{"role": "user", "content": "hi"}]},
            )
            self.assertEqual(status, 200)
            self.assertEqual(chat_resp["choices"][0]["message"]["content"], "reply:model-a")
            self.assertIn(spec_a.resolved_backend_key, manager.status_snapshot()["managed_processes"])

            # 3. SSE streaming works transparently.
            req = Request(
                f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
                data=json.dumps({"model": "model-a", "stream": True, "messages": []}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=15) as resp:
                sse_text = resp.read().decode("utf-8")
            self.assertIn("hello ", sse_text)
            self.assertIn("data: [DONE]", sse_text)

            # 4. Switching to model-b automatically unloads model-a (exclusive GPU slot).
            status, chat_b = _http_json(
                f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
                method="POST",
                payload={"model": "model-b", "messages": []},
            )
            self.assertEqual(status, 200)
            self.assertEqual(chat_b["choices"][0]["message"]["content"], "reply:model-b")
            managed = manager.status_snapshot()["managed_processes"]
            self.assertNotIn(spec_a.resolved_backend_key, managed)
            self.assertIn(spec_b.resolved_backend_key, managed)

            # 5. Idle reaper automatically unloads model-b after inactivity.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and manager.status_snapshot()["managed_processes"]:
                time.sleep(0.15)
            self.assertEqual(manager.status_snapshot()["managed_processes"], {})
            self.assertFalse(is_backend_healthy(spec_b.base_url))
        finally:
            server.shutdown()
            server.server_close()
            manager.shutdown()

    def test_custom_config_loader_and_admin_unload(self) -> None:
        cfg_path = Path(self._tmp.name) / "backends.json"
        port = _free_port()
        proxy_port = _free_port()
        cfg_path.write_text(
            json.dumps({
                "backends": [
                    {
                        "model_id": "custom-1",
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "command": [sys.executable, str(self._mock_script), str(port), "custom-1", "0.05"],
                        "max_context": 65536,
                    }
                ]
            }),
            encoding="utf-8",
        )
        specs = load_custom_backends(cfg_path)
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].max_context, 65536)

        manager = BackendManager(specs, idle_timeout_sec=0.0, poll_interval_sec=0.05)
        server = create_server("127.0.0.1", proxy_port, manager)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _http_json(
                f"http://127.0.0.1:{proxy_port}/v1/chat/completions",
                method="POST",
                payload={"model": "custom-1", "messages": []},
            )
            self.assertEqual(len(manager.status_snapshot()["managed_processes"]), 1)
            status, unload_resp = _http_json(
                f"http://127.0.0.1:{proxy_port}/admin/unload",
                method="POST",
                payload={},
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(unload_resp["stopped"]), 1)
            self.assertEqual(manager.status_snapshot()["managed_processes"], {})
        finally:
            server.shutdown()
            server.server_close()
            manager.shutdown()


if __name__ == "__main__":
    unittest.main()
