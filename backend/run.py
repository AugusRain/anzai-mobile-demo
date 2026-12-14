#!/usr/bin/env python3
"""Start the Anzai mobile backend.

    python backend/run.py --port 8787

Environment:
    ANZAI_AI_PROVIDER, ANZAI_AI_API_KEY, ANZAI_AI_MODEL, ANZAI_AI_BASE_URL
    ANZAI_PAIR_CODE, ANZAI_DATA_DIR, ANZAI_DEMO_AUTO_SESSION
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from pathlib import Path

from anzai_backend.config import Config
from anzai_backend.http import AnzaiServer


def main() -> int:
    parser = argparse.ArgumentParser(description="Anzai mobile backend")
    parser.add_argument("--host", help="listen host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="listen port (default 8787)")
    parser.add_argument("--data-dir", help="SQLite + media directory")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    repo_root = Path(__file__).resolve().parents[1]
    config = Config.from_env(repo_root)
    overrides = {}
    if args.host:
        overrides["host"] = args.host
    if args.port is not None:
        overrides["port"] = args.port
    if args.data_dir:
        overrides["data_dir"] = Path(args.data_dir).expanduser()
    if overrides:
        config = dataclasses.replace(config, **overrides)

    server = AnzaiServer(config)
    host, port = server.server_address[:2]
    print(f"Anzai backend: http://{host}:{port}", flush=True)
    print("Pages: /  /family  /elder", flush=True)
    print(
        f"AI: {'configured' if config.ai_configured else 'not configured'} "
        f"({config.ai_provider} / {config.ai_client_model})",
        flush=True,
    )
    print(
        "Pairing: "
        + ("enabled via ANZAI_PAIR_CODE" if config.pair_code else "disabled")
        + " | demo auto-session: "
        + ("on" if config.demo_auto_session else "off"),
        flush=True,
    )
    print(f"Data: {config.data_dir}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping ...", flush=True)
    finally:
        server.server_close()
        server.app.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
