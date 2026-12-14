"""Stable command-line entry points for the harness."""

import argparse
import json
from pathlib import Path
import sys

import httpx
import psycopg

from harness.config import load_settings
from harness.runner import replay, run_batch
from harness.store import Store


def _reset_erp(url: str) -> str:
    try:
        target = httpx.URL(url)
        if target.scheme not in {"http", "https"} or not target.host or (
            target.userinfo or target.query or target.fragment
        ):
            raise ValueError("invalid ERP base URL")
        with httpx.Client(timeout=30, trust_env=False) as client:
            response = client.post(f"{target}/_admin/reset")
            response.raise_for_status()
            response_body = response.json()
            if not isinstance(response_body, dict) or response_body.get("reset") is not True:
                raise ValueError("unexpected ERP reset response")
            return '{"reset":true}'
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise RuntimeError("ERP reset could not be confirmed. Retry reset before running invoices.") from None


def _reset_scope(settings) -> None:
    url = settings.erp_url.rstrip("/")
    if not settings.database_url:
        print(_reset_erp(url))
        return
    store = Store(settings.database_url)
    with store.erp_lock(url, exclusive=True):
        active = True
        try:
            store.begin_scope_reset(url)
        except psycopg.errors.UndefinedTable:
            active = False
        response = _reset_erp(url)
        if active:
            store.reset_scope(url)
        print(response)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    commands.add_parser("reset-scope")
    run = commands.add_parser("run")
    run.add_argument("--invoices", required=True, type=Path)
    run.add_argument("--out", required=True, type=Path)
    replay_command = commands.add_parser("replay")
    replay_command.add_argument("--run", required=True)
    replay_command.add_argument("--invoice", required=True)
    args = parser.parse_args()
    try:
        settings = load_settings()
        if args.command == "migrate":
            Store(settings.database_url).migrate()
        elif args.command == "reset-scope":
            _reset_scope(settings)
        elif args.command == "run":
            run_batch(settings, args.invoices, args.out)
        else:
            print(json.dumps(replay(settings, args.run, args.invoice), allow_nan=False))
            print(json.dumps({"model_calls": 0, "erp_calls": 0}))
    except KeyboardInterrupt:
        return 130
    except psycopg.Error:
        print("harness: database operation failed. Check DATABASE_URL, migrations, and permissions.", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError) as error:
        print(f"harness: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
