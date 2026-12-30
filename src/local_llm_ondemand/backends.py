"""Pluggable discovery for local OpenAI-compatible inference servers (Basalt, Strata, custom JSON)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import shutil
import string
import sys
from typing import Any, Mapping
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ModelBackendSpec:
    """Everything needed to route to and lazily launch one local model backend."""

    model_id: str
    display_name: str
    provider: str
    base_url: str
    command: tuple[str, ...] = ()
    cwd: str = ""
    env: tuple[tuple[str, str], ...] = ()
    max_context: int | None = None
    startup_timeout_sec: float = 180.0
    backend_key: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()
    upstream_model: str = ""

    @property
    def resolved_backend_key(self) -> str:
        return self.backend_key or f"{self.provider}:{self.base_url}"


def normalize_v1_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/v1") else f"{cleaned}/v1"


def root_url(v1_url: str) -> str:
    cleaned = v1_url.strip().rstrip("/")
    return cleaned[:-3] if cleaned.endswith("/v1") else cleaned


def _windows_drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    roots: list[Path] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:/")
        try:
            if root.exists():
                roots.append(root)
        except OSError:
            continue
    return roots


def _read_json(path: Path, *, strict: bool = False) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    if strict:
        raise ValueError("Cannot read a valid JSON configuration object")
    return None


def _extract_arg_int(args: Any, flag: str) -> int | None:
    if not isinstance(args, list):
        return None
    for idx, item in enumerate(args):
        if str(item) == flag and idx + 1 < len(args):
            try:
                return int(str(args[idx + 1]))
            except ValueError:
                return None
    return None


# --- Basalt discovery ---------------------------------------------------------------------------------------


def find_basalt_config() -> Path | None:
    for env_var in ("ONDEMAND_BASALT_CONFIG", "NONOKA_BASALT_CONFIG"):
        override = os.environ.get(env_var, "").strip()
        if override:
            candidate = Path(override).expanduser()
            return candidate if candidate.is_file() else None

    candidates: list[Path] = [
        Path.home() / "Basalt" / "basalt_config.json",
        Path.home() / ".config" / "basalt" / "basalt_config.json",
    ]
    for env_name in ("LOCALAPPDATA", "APPDATA"):
        root = os.environ.get(env_name, "").strip()
        if root:
            candidates.append(Path(root) / "Basalt" / "basalt_config.json")
    for drive in _windows_drive_roots():
        candidates.append(drive / "Basalt" / "basalt_config.json")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def find_basalt_executable() -> Path | None:
    for env_var in ("ONDEMAND_BASALT_EXE", "NONOKA_BASALT_EXE"):
        override = os.environ.get(env_var, "").strip()
        if override:
            candidate = Path(override).expanduser()
            return candidate if candidate.is_file() else None

    found = shutil.which("basalt")
    if found:
        return Path(found)

    candidates: list[Path] = []
    if os.name == "nt":
        for drive in _windows_drive_roots():
            base = drive / "Program Files" / "basalt"
            try:
                if base.is_dir():
                    candidates.extend(sorted(base.glob("*/bin/basalt.exe"), reverse=True))
                    direct = base / "bin" / "basalt.exe"
                    if direct.is_file():
                        candidates.append(direct)
            except OSError:
                continue
    else:
        candidates.extend([Path.home() / "basalt" / "bin" / "basalt", Path("/opt/basalt/bin/basalt")])
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def discover_basalt_models(*, strict: bool = False) -> list[ModelBackendSpec]:
    config_path = find_basalt_config()
    executable = find_basalt_executable()
    config = _read_json(config_path, strict=strict) if config_path is not None else None
    if not config:
        return []

    url_override = (os.environ.get("ONDEMAND_BASALT_URL") or os.environ.get("NONOKA_BASALT_URL") or "").strip()
    host = "127.0.0.1"
    port = 8090
    server = config.get("server")
    if isinstance(server, Mapping):
        host = str(server.get("host") or host).strip() or host
        try:
            port = int(server.get("port") or port)
        except (TypeError, ValueError):
            pass
    base_url = normalize_v1_url(url_override) if url_override else f"http://{host}:{port}/v1"

    cmd: tuple[str, ...] = ()
    cwd = ""
    if executable is not None and config_path is not None:
        cmd = (str(executable), "serve", "--config", str(config_path))
        cwd = str(executable.parent.parent)

    specs: list[ModelBackendSpec] = []
    seen: set[str] = set()
    revision = hash(json.dumps(config, sort_keys=True))
    for entry in config.get("models") or ():
        if not isinstance(entry, Mapping):
            continue
        model_file = str(entry.get("model") or "").strip()
        alias = str(entry.get("alias") or "").strip() or (Path(model_file).stem if model_file else "")
        if not alias or alias in seen:
            continue
        seen.add(alias)
        raw_ctx = entry.get("max-context") or entry.get("max_context")
        try:
            max_ctx = int(raw_ctx) if raw_ctx is not None else None
        except (TypeError, ValueError):
            max_ctx = None
        specs.append(
            ModelBackendSpec(
                model_id=alias,
                display_name=alias,
                provider="basalt",
                base_url=base_url,
                command=cmd,
                cwd=cwd,
                max_context=max_ctx,
                startup_timeout_sec=180.0,
                backend_key=f"basalt:{base_url}",
                metadata={"config_path": str(config_path), "config_revision": revision},
            )
        )
    return specs


# --- Strata discovery ---------------------------------------------------------------------------------------


def _strata_config_files() -> list[tuple[int, Path]]:
    for env_var in ("ONDEMAND_STRATA_CONFIG", "NONOKA_STRATA_CONFIG"):
        override = os.environ.get(env_var, "").strip()
        if override:
            path = Path(override).expanduser()
            if path.is_file():
                return [(0, path)]
            if path.is_dir():
                return [(0, p) for p in sorted(path.glob("*.json")) if not p.name.endswith(".choices.json")]
            return []

    found: list[tuple[int, Path]] = []
    roots: list[Path] = []
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        roots.append(Path(local_app) / "Strata")
    roots.append(Path.home() / ".strata")
    for root in roots:
        for priority, sub in ((1, "launch"), (2, "install")):
            directory = root / sub
            try:
                if not directory.is_dir():
                    continue
                for item in sorted(directory.glob("*.json")):
                    if item.name.endswith(".choices.json") or item.name.startswith("."):
                        continue
                    found.append((priority, item))
            except OSError:
                continue
    return found


def _resolve_strata_cmd(config: Mapping[str, Any], config_path: Path, port: int) -> tuple[tuple[str, ...], str, tuple[tuple[str, str], ...]]:
    cwd_raw = str(config.get("cwd") or "").strip()
    control_dir = Path(cwd_raw) if cwd_raw else None
    if control_dir is None or not control_dir.is_dir():
        override = (os.environ.get("ONDEMAND_STRATA_DIR") or os.environ.get("NONOKA_STRATA_DIR") or "").strip()
        if override:
            control_dir = Path(override).expanduser()
        else:
            for drive in _windows_drive_roots():
                candidate = drive / "Program Files" / "Strata" / "control"
                if candidate.is_dir():
                    control_dir = candidate
                    break
    if control_dir is None or not control_dir.is_dir():
        return (), "", ()
    server_script = control_dir / "serve" / "server.py"
    if not server_script.is_file():
        return (), "", ()
    py_candidates = [
        control_dir / "python" / ("python.exe" if os.name == "nt" else "python3"),
        control_dir / "python" / "python",
    ]
    python_exe = next((p for p in py_candidates if p.is_file()), Path(sys.executable))
    cmd = (str(python_exe), str(server_script), "--engine", "strata", "--config", str(config_path), "--port", str(port))
    raw_env = config.get("env")
    extra_env = tuple((str(k), str(v)) for k, v in raw_env.items()) if isinstance(raw_env, Mapping) else ()
    return cmd, str(control_dir), extra_env


def discover_strata_models(*, strict: bool = False) -> list[ModelBackendSpec]:
    url_override = (os.environ.get("ONDEMAND_STRATA_URL") or os.environ.get("NONOKA_STRATA_URL") or "").strip()
    best: dict[str, tuple[tuple[int, int, str], ModelBackendSpec]] = {}
    for priority, path in _strata_config_files():
        config = _read_json(path, strict=strict)
        if not config:
            continue
        model_name = str(config.get("model_name") or "").strip()
        if not model_name:
            continue
        display_name = str(config.get("display_name") or model_name).strip()
        host = str(config.get("host") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int(config.get("port") or 8096)
        except (TypeError, ValueError):
            port = 8096
        base_url = normalize_v1_url(url_override) if url_override else f"http://{host}:{port}/v1"
        max_ctx = _extract_arg_int(config.get("args"), "--max-context")
        cmd, cwd, extra_env = _resolve_strata_cmd(config, path, port)
        spec = ModelBackendSpec(
            model_id=model_name,
            display_name=display_name,
            provider="strata",
            base_url=base_url,
            command=cmd,
            cwd=cwd,
            env=extra_env,
            max_context=max_ctx,
            startup_timeout_sec=240.0,
            backend_key=f"strata:{path.stem}:{base_url}",
            metadata={"config_path": str(path), "config_revision": hash(json.dumps(config, sort_keys=True))},
        )
        ctx_rank = 0 if (max_ctx is not None and 65_536 <= max_ctx <= 262_144) else 1
        rank = (priority, ctx_rank, path.name.lower())
        existing = best.get(model_name)
        if existing is None or rank < existing[0]:
            best[model_name] = (rank, spec)
    return [item[1] for item in sorted(best.values(), key=lambda pair: pair[0])]


# --- Generic custom JSON backend config ---------------------------------------------------------------------


def load_custom_backends(config_path: Path | None, *, strict: bool = False) -> list[ModelBackendSpec]:
    if config_path is None:
        return []
    data = _read_json(config_path, strict=strict)
    if data is None:
        return []
    entries = data.get("backends")
    if not isinstance(entries, list):
        raise ValueError("Expected a backends array")
    specs: list[ModelBackendSpec] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("Expected a backend object")
        model_id = entry.get("model_id")
        if not isinstance(model_id, str) or not model_id.strip() or model_id.strip() in seen:
            raise ValueError("Each backend needs a unique non-empty model_id")
        model_id = model_id.strip()
        seen.add(model_id)
        base_url = normalize_v1_url(str(entry.get("base_url") or ""))
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0:
            raise ValueError("Expected an HTTP(S) base_url")
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list) or any(not isinstance(a, str) or not a.strip() for a in aliases):
            raise ValueError("aliases must be an array of non-empty strings")
        upstream_model = entry.get("upstream_model", "")
        if not isinstance(upstream_model, str):
            raise ValueError("upstream_model must be a string")
        timeout = float(entry.get("startup_timeout_sec", 180.0))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("startup_timeout_sec must be positive and finite")
        raw_cmd = entry.get("command")
        if raw_cmd is not None and not isinstance(raw_cmd, list):
            raise ValueError("command must be an array")
        cmd = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, list) else ()
        raw_env = entry.get("env")
        env = tuple((str(k), str(v)) for k, v in raw_env.items()) if isinstance(raw_env, Mapping) else ()
        raw_ctx = entry.get("max_context")
        try:
            max_ctx = int(raw_ctx) if raw_ctx is not None else None
        except (TypeError, ValueError):
            max_ctx = None
        specs.append(
            ModelBackendSpec(
                model_id=model_id,
                display_name=str(entry.get("display_name") or model_id),
                provider=str(entry.get("provider") or "custom"),
                base_url=base_url,
                command=cmd,
                cwd=str(entry.get("cwd") or ""),
                env=env,
                max_context=max_ctx,
                startup_timeout_sec=timeout,
                backend_key=str(entry.get("backend_key") or ""),
                aliases=tuple(dict.fromkeys(a.strip() for a in aliases)),
                upstream_model=upstream_model.strip(),
            )
        )
    return specs


def discover_all_backends(
    *,
    custom_config: Path | None = None,
    enable_auto_discovery: bool = True,
    strict: bool = False,
) -> list[ModelBackendSpec]:
    """Combine custom backends (highest priority) with optional Basalt/Strata auto-discovery."""

    merged: dict[str, ModelBackendSpec] = {}
    for spec in load_custom_backends(custom_config, strict=strict):
        merged[spec.model_id] = spec
    if enable_auto_discovery:
        for spec in (*discover_basalt_models(strict=strict), *discover_strata_models(strict=strict)):
            merged.setdefault(spec.model_id, spec)
    return list(merged.values())
