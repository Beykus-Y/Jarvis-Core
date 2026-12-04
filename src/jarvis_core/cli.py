"""Local command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .app import create_application
from .auth import hash_password
from .config import DEFAULT_PORT, LOOPBACK_HOST, Settings
from .db import Database

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _settings_from_args(args: argparse.Namespace) -> Settings:
    base = Settings.from_env()
    public_base_url = (
        args.public_base_url or os.environ.get("JARVIS_PUBLIC_BASE_URL") or f"http://{args.host}:{args.port}"
    )
    auth_mode = args.auth_mode or base.auth_mode
    return replace(
        base,
        host=args.host,
        port=args.port,
        data_dir=Path(args.data_dir).expanduser() if args.data_dir else base.data_dir,
        db_path=Path(args.db_path).expanduser() if args.db_path else None,
        public_base_url=public_base_url,
        auth_mode=auth_mode,
        trust_proxy_headers=args.trust_proxy_headers or base.trust_proxy_headers,
        allow_loopback_http_webhooks=args.allow_loopback_http_webhooks or base.allow_loopback_http_webhooks,
        log_level=(args.log_level or base.log_level).upper(),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jarvis-core",
        description="Localhost-only agent execution layer (0.2).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the Streamable HTTP MCP server")
    serve.add_argument("--host", default=LOOPBACK_HOST, help="Jarvis Core permits only 127.0.0.1")
    serve.add_argument("--port", type=int, default=int(os.environ.get("JARVIS_PORT", DEFAULT_PORT)))
    serve.add_argument("--data-dir", help="State directory (default: ~/.local/share/jarvis-core)")
    serve.add_argument("--db-path", help="SQLite path (default: <data-dir>/jarvis.db)")
    serve.add_argument("--public-base-url", help="Public origin, e.g. https://jarvis.beykus.fun")
    serve.add_argument("--auth-mode", choices=("none", "oauth"), help="OAuth authorization mode")
    serve.add_argument(
        "--trust-proxy-headers",
        action="store_true",
        help="Trust X-Forwarded-For from the local reverse proxy for login throttling",
    )
    serve.add_argument(
        "--allow-loopback-http-webhooks",
        action="store_true",
        help="Development only: allow http:// callbacks to 127.0.0.1/localhost",
    )
    serve.add_argument("--log-level", choices=LOG_LEVELS, default=None)

    init_db = subparsers.add_parser("init-db", help="Create or verify the SQLite schema")
    init_db.add_argument("--data-dir", help="State directory")
    init_db.add_argument("--db-path", help="SQLite path")

    info = subparsers.add_parser("info", help="Show local configuration and non-sensitive counters")
    info.add_argument("--data-dir", help="State directory")
    info.add_argument("--db-path", help="SQLite path")

    supervisor = subparsers.add_parser("supervisor", help="Run the independent agent supervisor")
    supervisor.add_argument("--data-dir", help="State directory")
    supervisor.add_argument("--db-path", help="SQLite path")
    supervisor.add_argument("--log-level", choices=LOG_LEVELS, default=None)

    worker = subparsers.add_parser("agent-worker", help="Run the isolated executor worker")
    worker.add_argument("--worker-root", help="Worker spool/worktree root")
    worker.add_argument("--log-level", choices=LOG_LEVELS, default=None)

    subparsers.add_parser("hash-password", help="Generate a scrypt hash for JARVIS_OAUTH_PASSWORD_HASH")

    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "serve":
        # Common serve options are not present on other subcommands.
        settings = _settings_from_args(args)
        logging.basicConfig(
            level=getattr(logging, settings.log_level),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        application = create_application(settings)
        import uvicorn

        print(
            f"Jarvis Core {__version__} listening on http://{settings.host}:{settings.port}/mcp "
            f"(MCP 2026-07-28; SQLite: {settings.database_path})",
            flush=True,
        )
        if settings.allow_loopback_http_webhooks:
            print("WARNING: insecure loopback HTTP webhooks are enabled for development.", flush=True)
        uvicorn.run(
            application.app,
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
        return 0

    if args.command == "hash-password":
        import getpass

        first = getpass.getpass("Owner password: ")
        second = getpass.getpass("Repeat password: ")
        if first != second:
            print("Passwords do not match", file=sys.stderr)
            return 2
        try:
            print(hash_password(first))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0

    if args.command == "agent-worker":
        from .agents.worker import WorkerConfig, run_worker

        if args.worker_root:
            os.environ["JARVIS_WORKER_ROOT"] = args.worker_root
        os.umask(0o007)
        logging.basicConfig(
            level=getattr(logging, (args.log_level or "INFO").upper()),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        try:
            return run_worker(WorkerConfig.from_env())
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    if args.command == "supervisor":
        import asyncio

        from .agents.supervisor import run_supervisor

        os.umask(0o007)
        base = Settings.from_env()
        settings = replace(
            base,
            data_dir=Path(args.data_dir).expanduser() if args.data_dir else base.data_dir,
            db_path=Path(args.db_path).expanduser() if args.db_path else None,
            log_level=(args.log_level or base.log_level).upper(),
        )
        logging.basicConfig(
            level=getattr(logging, settings.log_level),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        return asyncio.run(run_supervisor(settings))

    if args.command == "init-db":
        base = Settings.from_env()
        settings = replace(
            base,
            data_dir=Path(args.data_dir).expanduser() if args.data_dir else base.data_dir,
            db_path=Path(args.db_path).expanduser() if args.db_path else None,
        )
        database = Database(settings.database_path)
        database.open()
        version = database.scalar("PRAGMA user_version")
        database.close()
        print(f"SQLite ready: {settings.database_path} (schema version {version})")
        return 0

    if args.command == "info":
        base = Settings.from_env()
        settings = replace(
            base,
            data_dir=Path(args.data_dir).expanduser() if args.data_dir else base.data_dir,
            db_path=Path(args.db_path).expanduser() if args.db_path else None,
        )
        payload = {
            "version": __version__,
            "host": settings.host,
            "port": settings.port,
            "data_dir": str(settings.data_dir),
            "database_path": str(settings.database_path),
            "public_base_url": settings.public_base_url,
            "public_mcp_url": settings.public_mcp_url,
            "auth_mode": settings.auth_mode,
            "worker_root": str(settings.worker_root) if settings.worker_root else None,
            "executor_user": settings.executor_user,
            "worker_isolated": settings.worker_isolated,
            "callback_https_required": not settings.allow_loopback_http_webhooks,
            "protocol_versions": {
                "modern": ["2026-07-28"],
                "legacy": ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"],
            },
        }
        print(json.dumps(payload, indent=2))
        return 0

    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
