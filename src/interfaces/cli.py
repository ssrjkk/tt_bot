import argparse
import asyncio
import sys
from pathlib import Path
from typing import List, Optional

from src.core.config import load_settings
from src.core.crypto import SecretBox, generate_master_key
from src.core.version import BOT_VERSION
from src.ingest.opsgenie import import_opsgenie_json
from src.storage.sqlite_repo import SQLiteRepository
from src.storage.yaml_sync import load_monitors_yaml, sync_yaml_monitors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tt_bot", description=f"tt_bot v{BOT_VERSION} CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("gen-key", help="Generate AES-256-GCM master key")
    sub.add_parser("reencrypt-secrets", help="Rotate encrypted secrets")
    p_bak = sub.add_parser("backup", help="Online SQLite VACUUM INTO backup")
    p_bak.add_argument("dest", help="Destination backup .db path")
    p_val = sub.add_parser("validate-yaml", help="Validate monitors.yaml")
    p_val.add_argument("path", help="Path to YAML file")
    p_sync = sub.add_parser("sync-yaml", help="Sync monitors.yaml into SQLite")
    p_sync.add_argument("path", help="Path to YAML file")
    p_sync.add_argument("--user-id", type=int, required=True)
    p_ops = sub.add_parser("import-opsgenie", help="Import Opsgenie JSON")
    p_ops.add_argument("path", help="Path to JSON export")
    p_ops.add_argument("--user-id", type=int, required=True)
    return parser


async def _run_async(args: argparse.Namespace) -> int:
    settings = load_settings(require_token=False)
    repo = SQLiteRepository(
        settings.db_path,
        max_tasks_per_user=settings.max_tasks_per_user,
        max_queue_size=settings.max_queue_size,
    )
    await repo.init_db()
    try:
        if args.command == "reencrypt-secrets":
            if not settings.encryption_keys:
                print("ENCRYPTION_KEYS is not set", file=sys.stderr)
                return 1
            cnt = await repo.reencrypt_all_secrets(SecretBox(settings.encryption_keys))
            print(f"Rotated secrets: {cnt}")
            return 0
        if args.command == "backup":
            await repo.backup_to(args.dest)
            print(f"Backup written to {args.dest}")
            return 0
        if args.command == "sync-yaml":
            print(await sync_yaml_monitors(repo, args.user_id, args.path))
            return 0
        if args.command == "import-opsgenie":
            raw = Path(args.path).read_text(encoding="utf-8")
            print(await import_opsgenie_json(repo, args.user_id, raw))
            return 0
        return 1
    finally:
        await repo.close()


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "gen-key":
        print(f"k1:{generate_master_key()}")
        return 0
    if args.command == "validate-yaml":
        specs = load_monitors_yaml(args.path)
        print(f"YAML valid: {len(specs)} monitor(s)")
        return 0
    return asyncio.run(_run_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
