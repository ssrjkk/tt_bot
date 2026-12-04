import json
import logging
from unittest.mock import AsyncMock

import pytest

from src.interfaces.cli import main as cli_main
from src.main import JsonLogFormatter, _register_commands


def test_cli_gen_key_validate_backup_and_reencrypt(tmp_path, monkeypatch, capsys):
    assert cli_main(["gen-key"]) == 0
    key_out = capsys.readouterr().out.strip()
    assert key_out.startswith("k1:")

    yml = tmp_path / "m.yaml"
    yml.write_text(
        "monitors:\n  - title: Test\n    endpoint: https://example.com\n",
        encoding="utf-8",
    )
    assert cli_main(["validate-yaml", str(yml)]) == 0

    db_path = tmp_path / "cli.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("ENCRYPTION_KEYS", key_out)
    assert cli_main(["sync-yaml", str(yml), "--user-id", "42"]) == 0
    assert cli_main(["reencrypt-secrets"]) == 0

    bak = tmp_path / "bak.db"
    assert cli_main(["backup", str(bak)]) == 0
    assert bak.exists()

    ops_file = tmp_path / "ops.json"
    ops_file.write_text(
        json.dumps({"heartbeats": [{"name": "Job", "interval": 5}]}),
        encoding="utf-8",
    )
    assert cli_main(["import-opsgenie", str(ops_file), "--user-id", "42"]) == 0


def test_json_log_formatter():
    fmt = JsonLogFormatter()
    rec = logging.LogRecord("tt", logging.INFO, __file__, 1, "hello", (), None)
    data = json.loads(fmt.format(rec))
    assert data["msg"] == "hello" and data["level"] == "INFO"


@pytest.mark.asyncio
async def test_registered_bot_command_menu_is_the_full_surface():
    bot = AsyncMock()
    await _register_commands(bot)
    names = [cmd.command for cmd in bot.set_my_commands.call_args.args[0]]
    assert len(names) == len(set(names)), "дубликат в меню команд"
    assert set(names) == {
        "start",
        "add",
        "status",
        "incidents",
        "stats",
        "export",
        "help",
        "cancel",
        "link",
        "tree",
        "impact",
        "recheck",
        "maintenance",
        "heartbeats",
        "expect",
        "contract",
        "header",
    }
