"""Thread-safe on-demand backend lifecycle manager with singleflight start, VRAM mutual exclusion, and idle unload."""

from __future__ import annotations

import atexit
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Mapping
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .backends import ModelBackendSpec, normalize_v1_url, root_url


def _host_port(url: str) -> tuple[str, int] | None:
    parsed = urlsplit(url)
    if not parsed.hostname:
        return None
    if parsed.port is not None:
        return parsed.hostname, parsed.port
    return parsed.hostname, 443 if parsed.scheme == "https" else 80


def tcp_open(url: str, timeout: float = 0.4) -> bool:
    target = _host_port(url)
    if target is None:
        return False
    try:
        with socket.create_connection(target, timeout=timeout):
            return True
    except OSError:
        return False


def http_get_json(url: str, timeout: float = 1.0) -> Any | None:
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "local-llm-ondemand"})
    try:
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - local loopback endpoint
            if resp.status >= 400:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, URLError, ValueError):
        return None


def is_backend_healthy(base_url: str) -> bool:
    """Return True only when the local server is genuinely ready (rejecting loading/starting states)."""

    if not base_url or not tcp_open(base_url):
        return False
    health = http_get_json(f"{root_url(base_url)}/health", timeout=1.0)
    if isinstance(health, Mapping):
        status = str(health.get("status") or "").lower()
        if status in {"loading", "starting", "initializing", "error", "unhealthy"}:
            return False
        load = health.get("load")
        if isinstance(load, Mapping):
            percent = load.get("percent")
            if isinstance(percent, (int, float)):
                return percent >= 100
        return True
    models = http_get_json(f"{normalize_v1_url(base_url)}/models", timeout=1.0)
    return isinstance(models, Mapping) and isinstance(models.get("data"), list)


@dataclass
class _ManagedProcess:
    backend_key: str
    base_url: str
    proc: subprocess.Popen[Any]
    last_used_at: float


@dataclass
class _BackendStats:
    in_flight: int = 0
    request_count: int = 0
    last_startup_sec: float | None = None
    last_error: str | None = None
    log_path: str | None = None


def _build_routes(specs: list[ModelBackendSpec]) -> dict[str, ModelBackendSpec]:
    routes: dict[str, ModelBackendSpec] = {}
    for spec in specs:
        for name in (spec.model_id, *spec.aliases):
            if name in routes and routes[name] is not spec:
                raise ValueError(f"Ambiguous model or alias: {name}")
            routes[name] = spec
    return routes


def _launch_identity(spec: ModelBackendSpec) -> tuple[Any, ...]:
    # Alias and upstream name changes only affect routing, not the running server.
    return (spec.resolved_backend_key, spec.base_url, spec.command, spec.cwd, spec.env,
            spec.metadata.get("config_revision"))


class BackendManager:
    """Manages lazy startup, VRAM slot mutual exclusion, and idle unloading of local LLM servers."""

    def __init__(
        self,
        specs: list[ModelBackendSpec],
        *,
        idle_timeout_sec: float = 300.0,
        autostart: bool = True,
        exclusive_gpu_slot: bool = True,
        poll_interval_sec: float = 0.25,
        reaper_interval_sec: float = 5.0,
        log: Callable[[str], None] | None = None,
        spec_loader: Callable[[], list[ModelBackendSpec]] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._reload_lock = threading.Lock()
        self._spec_loader = spec_loader
        self._slot_lock = threading.Lock()
        self._start_locks: dict[str, threading.Lock] = {}
        self._specs = list(specs)
        self._routes = _build_routes(specs)
        self._stats = {s.resolved_backend_key: _BackendStats() for s in specs}
        self._draining: dict[str, str] = {}
        self._managed: dict[str, _ManagedProcess] = {}
        self._idle_timeout_sec = max(0.0, float(idle_timeout_sec))
        self._autostart = bool(autostart)
        self._exclusive_gpu_slot = bool(exclusive_gpu_slot)
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._reaper_interval_sec = max(0.2, float(reaper_interval_sec))
        self._log = log or (lambda msg: None)
        self._stop_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        if self._idle_timeout_sec > 0:
            self._reaper_thread = threading.Thread(target=self._reaper_loop, name="ondemand-idle-reaper", daemon=True)
            self._reaper_thread.start()
        atexit.register(self.shutdown)

    def list_models(self) -> list[ModelBackendSpec]:
        with self._lock:
            return list(self._specs)

    def resolve_spec(self, model_id: str | None) -> ModelBackendSpec | None:
        with self._lock:
            if not model_id and len(self._specs) == 1:
                return self._specs[0]
            return self._routes.get(model_id) if model_id else None

    def reload(self) -> list[ModelBackendSpec]:
        """Validate a new routing table before publishing it. Let old requests finish."""
        if self._spec_loader is None:
            raise RuntimeError("No backend configuration loader configured")
        with self._reload_lock:
            specs = self._spec_loader()
            routes = _build_routes(specs)
            launches = {_launch_identity(s) for s in specs}
            with self._lock:
                retired = []
                for old in self._specs:
                    key = old.resolved_backend_key
                    if _launch_identity(old) in launches:
                        continue
                    if self._stats[key].in_flight:
                        self._draining[key] = old.base_url
                    elif key in self._managed:
                        retired.append(self._detach(key))
                for spec in specs:
                    self._stats.setdefault(spec.resolved_backend_key, _BackendStats())
                self._specs = list(specs)
                self._routes = routes
            for item in retired:
                self._stop_detached(item)
            return specs

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            stats = {key: vars(value).copy() for key, value in self._stats.items()}
            active = {}
            for key, item in self._managed.items():
                alive = item.proc.poll() is None
                active[key] = {
                    "base_url": item.base_url,
                    "pid": item.proc.pid,
                    "alive": alive,
                    **stats[key],
                    "idle_seconds": round(max(0.0, now - item.last_used_at), 2),
                }
            return {
                "autostart": self._autostart,
                "idle_timeout_sec": self._idle_timeout_sec,
                "exclusive_gpu_slot": self._exclusive_gpu_slot,
                "models": [
                    {
                        "id": s.model_id,
                        "aliases": list(s.aliases),
                        "upstream_model": s.upstream_model or s.model_id,
                        "backend_key": s.resolved_backend_key,
                        "provider": s.provider,
                        "base_url": s.base_url,
                        "max_context": s.max_context,
                        "can_autostart": bool(s.command),
                    }
                    for s in self._specs
                ],
                "backend_stats": stats,
                "managed_processes": active,
            }

    def _start_lock_for(self, key: str) -> threading.Lock:
        if self._exclusive_gpu_slot:
            # Two different cold starts must not both observe an empty GPU slot.
            return self._slot_lock
        with self._lock:
            lock = self._start_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._start_locks[key] = lock
            return lock

    def _terminate_proc(self, item: _ManagedProcess) -> None:
        if item.proc.poll() is not None:
            return
        self._log(f"[ondemand] stopping backend {item.backend_key} (pid={item.proc.pid})")
        try:
            item.proc.terminate()
            item.proc.wait(timeout=5.0)
        except Exception:  # noqa: BLE001
            try:
                item.proc.kill()
                item.proc.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass

    def _detach(self, key: str) -> _ManagedProcess:
        # Called under _lock. Keep the port reserved until termination completes.
        item = self._managed.pop(key)
        self._draining[key] = item.base_url
        return item

    def _stop_detached(self, item: _ManagedProcess) -> None:
        try:
            self._terminate_proc(item)
        finally:
            with self._lock:
                self._draining.pop(item.backend_key, None)

    def unload(self, backend_key: str | None = None) -> list[str]:
        """Stop managed backends (all or a specific key) to release GPU VRAM."""

        to_stop: list[_ManagedProcess] = []
        with self._lock:
            keys = [backend_key] if backend_key else list(self._managed.keys())
            for key in keys:
                if key in self._managed and not self._stats[key].in_flight:
                    to_stop.append(self._detach(key))
        for item in to_stop:
            self._stop_detached(item)
        return [item.backend_key for item in to_stop]

    def ensure_ready(self, model_id: str | None) -> ModelBackendSpec:
        """Ensure the backend serving `model_id` is healthy, lazily starting it if needed."""

        spec = self._acquire(model_id, count_request=False)
        self.release_request(spec)
        return spec

    def acquire_request(self, model_id: str | None) -> ModelBackendSpec:
        return self._acquire(model_id, count_request=True)

    def _acquire(self, model_id: str | None, *, count_request: bool) -> ModelBackendSpec:
        # Pin the resolved configuration before waiting for the singleflight lock.
        with self._lock:
            spec = self.resolve_spec(model_id)
            if spec is None:
                raise KeyError(f"Unknown model: {model_id!r}")
            key = spec.resolved_backend_key
            stats = self._stats[key]
            if count_request:
                stats.request_count += 1
            if key in self._draining or spec.base_url in self._draining.values():
                stats.last_error = "Previous backend is draining. Retry shortly."
                raise RuntimeError(stats.last_error)
            stats.in_flight += 1
        try:
            self._ensure_ready(spec)
        except Exception as exc:
            self.record_error(spec, str(exc))
            self.release_request(spec)
            raise
        return spec

    def _ensure_ready(self, spec: ModelBackendSpec) -> None:
        key = spec.resolved_backend_key

        with self._start_lock_for(key):
            if is_backend_healthy(spec.base_url):
                return

            with self._lock:
                current = self._managed.get(key)
                if current is not None and current.proc.poll() is None:
                    raise RuntimeError(f"Running backend for {spec.model_id} is not healthy")
                self._managed.pop(key, None)

            if not self._autostart:
                raise RuntimeError(
                    f"Backend for {spec.model_id} ({spec.base_url}) is not running and autostart is disabled."
                )
            if not spec.command:
                raise RuntimeError(
                    f"Backend for {spec.model_id} ({spec.base_url}) is not running and has no launch command."
                )

            if self._exclusive_gpu_slot:
                with self._lock:
                    other_keys = [k for k in self._managed if k != key]
                    if any(self._stats[k].in_flight for k in other_keys) or any(k != key for k in self._draining):
                        raise RuntimeError("GPU slot is busy. Retry when the active backend is idle.")
                    previous = [self._detach(k) for k in other_keys]
                for item in previous:
                    self._stop_detached(item)

            self._log(f"[ondemand] starting {spec.provider} backend for {spec.model_id} -> {spec.base_url}")
            started_at = time.monotonic()
            try:
                proc = self._spawn(spec)
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"Cannot launch backend for {spec.model_id}: {type(exc).__name__}") from exc
            with self._lock:
                self._managed[key] = _ManagedProcess(
                    backend_key=key,
                    base_url=spec.base_url,
                    proc=proc,
                    last_used_at=started_at,
                )

            deadline = started_at + spec.startup_timeout_sec
            try:
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise RuntimeError(
                            f"Backend process for {spec.model_id} exited early with code {proc.returncode}"
                        )
                    if is_backend_healthy(spec.base_url):
                        with self._lock:
                            self._stats[key].last_startup_sec = round(time.monotonic() - started_at, 6)
                        self._log(f"[ondemand] backend ready: {spec.model_id} ({spec.base_url})")
                        return
                    time.sleep(self._poll_interval_sec)
                raise TimeoutError(
                    f"Timed out waiting {spec.startup_timeout_sec:g}s for {spec.model_id} ({spec.base_url})"
                )
            except Exception:
                with self._lock:
                    failed = self._managed.pop(key)
                self._terminate_proc(failed)
                raise

    def record_error(self, spec: ModelBackendSpec, message: str) -> None:
        with self._lock:
            self._stats[spec.resolved_backend_key].last_error = message

    def release_request(self, spec: ModelBackendSpec) -> None:
        key = spec.resolved_backend_key
        retired = None
        with self._lock:
            stats = self._stats[key]
            stats.in_flight -= 1
            item = self._managed.get(key)
            if item is not None:
                item.last_used_at = time.monotonic()
            if not stats.in_flight and (key in self._draining or self._stop_event.is_set()):
                if item is not None:
                    retired = self._detach(key)
                else:
                    self._draining.pop(key, None)
        if retired is not None:
            self._stop_detached(retired)

    def _spawn(self, spec: ModelBackendSpec) -> subprocess.Popen[Any]:
        env = dict(os.environ)
        for k, v in spec.env:
            env[k] = v
        log_dir = Path(tempfile.gettempdir()) / "local-llm-ondemand"
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in spec.resolved_backend_key)
        log_path = log_dir / f"{safe_name}.log"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with log_path.open("ab") as handle:
            with self._lock:
                self._stats[spec.resolved_backend_key].log_path = str(log_path)
            return subprocess.Popen(
                list(spec.command),
                cwd=spec.cwd or None,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )

    def _reaper_loop(self) -> None:
        while not self._stop_event.wait(self._reaper_interval_sec):
            if self._idle_timeout_sec <= 0:
                continue
            now = time.monotonic()
            expired: list[_ManagedProcess] = []
            with self._lock:
                for key in list(self._managed.keys()):
                    item = self._managed[key]
                    if self._stats[key].in_flight:
                        continue
                    if item.proc.poll() is not None:
                        self._managed.pop(key, None)
                        continue
                    if (now - item.last_used_at) >= self._idle_timeout_sec:
                        expired.append(self._detach(key))
            for item in expired:
                self._log(f"[ondemand] idle timeout reached; unloading {item.backend_key}")
                self._stop_detached(item)

    def shutdown(self) -> None:
        self._stop_event.set()
        self.unload()
