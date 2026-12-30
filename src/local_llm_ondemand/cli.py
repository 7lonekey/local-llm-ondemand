"""CLI entrypoint for `local-llm-ondemand`."""

from __future__ import annotations

import argparse
from functools import partial
import os
from pathlib import Path
import sys

from .backends import discover_all_backends
from .lifecycle import BackendManager
from .proxy import create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local-llm-ondemand",
        allow_abbrev=False,
        description="OpenAI-compatible on-demand local LLM proxy & VRAM coordinator",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8099, help="Bind port (default: 8099)")
    parser.add_argument("--config", type=Path, default=None, help="Optional custom backends.json path")
    parser.add_argument("--cors", action="store_true", help="Allow cross-origin browser requests from any origin")
    parser.add_argument("--api-key-env", metavar="NAME", help="Require a Bearer key from environment variable NAME")
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=300.0,
        help="Seconds of inactivity before unloading a managed backend (0 disables, default: 300)",
    )
    parser.add_argument("--no-auto-discover", action="store_true", help="Disable Basalt/Strata auto-discovery")
    parser.add_argument("--no-autostart", action="store_true", help="Only proxy to already-running backends")
    parser.add_argument(
        "--allow-concurrent-backends",
        action="store_true",
        help="Allow multiple managed backends to stay loaded in VRAM simultaneously",
    )
    args = parser.parse_args(argv)

    api_key = None
    if args.api_key_env is not None:
        # Consume the variable before discovery or spawning any inference process.
        api_key = os.environ.pop(args.api_key_env, "")
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            parser.error("--api-key-env requires a non-empty environment value of visible ASCII without spaces")

    discover = partial(
        discover_all_backends,
        custom_config=args.config,
        enable_auto_discovery=not args.no_auto_discover,
    )
    specs = discover()
    manager = BackendManager(
        specs,
        spec_loader=partial(discover, strict=True),
        idle_timeout_sec=args.idle_timeout,
        autostart=not args.no_autostart,
        exclusive_gpu_slot=not args.allow_concurrent_backends,
        log=lambda msg: print(msg, flush=True),
    )
    server = create_server(args.host, args.port, manager, cors=args.cors, api_key=api_key)
    print(
        f"[ondemand] listening on http://{args.host}:{args.port}/v1 "
        f"(models={len(specs)}, idle_timeout={int(args.idle_timeout)}s)",
        flush=True,
    )
    for spec in specs:
        print(f"  - {spec.model_id} [{spec.provider}] -> {spec.base_url}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[ondemand] shutting down...", flush=True)
    finally:
        server.server_close()
        manager.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
