from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telegram_codex_bot.config import Config, _parse_accounts


class ConfigTests(unittest.TestCase):
    def test_parse_multiple_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            accounts = _parse_accounts(f"one={first},two={second}")
            self.assertEqual(accounts, {"one": first, "two": second})

    def test_rejects_empty_user_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / "codex"
            codex.touch()
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "TELEGRAM_ALLOWED_USER_IDS": "",
                "CODEX_BIN": str(codex),
                "CODEX_CWD": temp,
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "must not be empty"):
                    Config.from_env()

    def test_danger_full_access_requires_explicit_acknowledgement(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / "codex"
            codex.touch()
            account = Path(temp) / "account"
            account.mkdir()
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "TELEGRAM_ALLOWED_USER_IDS": "123",
                "CODEX_BIN": str(codex),
                "CODEX_CWD": temp,
                "CODEX_ACCOUNTS": f"default={account}",
                "CODEX_SANDBOX": "danger-full-access",
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(
                    ValueError, "CODEX_ALLOW_DANGER_FULL_ACCESS=true"
                ):
                    Config.from_env()

    def test_danger_full_access_is_accepted_when_acknowledged(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / "codex"
            codex.touch()
            account = Path(temp) / "account"
            account.mkdir()
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "TELEGRAM_ALLOWED_USER_IDS": "123",
                "CODEX_BIN": str(codex),
                "CODEX_CWD": temp,
                "CODEX_ACCOUNTS": f"default={account}",
                "CODEX_SANDBOX": "danger-full-access",
                "CODEX_ALLOW_DANGER_FULL_ACCESS": "true",
            }
            with patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

            self.assertEqual(config.codex_sandbox, "danger-full-access")
            self.assertIsNone(config.antigravity_bin)

    def test_antigravity_config_is_parsed_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / "codex"
            codex.touch()
            agy = Path(temp) / "agy"
            agy.touch()
            account = Path(temp) / "account"
            account.mkdir()
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "TELEGRAM_ALLOWED_USER_IDS": "123",
                "CODEX_BIN": str(codex),
                "CODEX_CWD": temp,
                "CODEX_ACCOUNTS": f"default={account}",
                "ANTIGRAVITY_ENABLED": "true",
                "ANTIGRAVITY_BIN": str(agy),
                "ANTIGRAVITY_ACCOUNT_NAME": "agy",
                "ANTIGRAVITY_MODEL": "gemini-4-neon",
            }
            with patch.dict(os.environ, env, clear=True):
                config = Config.from_env()

            self.assertEqual(config.antigravity_bin, str(agy))
            self.assertEqual(config.antigravity_account_name, "agy")
            self.assertEqual(config.antigravity_model, "gemini-4-neon")

    def test_antigravity_account_name_conflict_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / "codex"
            codex.touch()
            agy = Path(temp) / "agy"
            agy.touch()
            account = Path(temp) / "account"
            account.mkdir()
            env = {
                "TELEGRAM_BOT_TOKEN": "token",
                "TELEGRAM_ALLOWED_USER_IDS": "123",
                "CODEX_BIN": str(codex),
                "CODEX_CWD": temp,
                "CODEX_ACCOUNTS": f"default={account}",
                "ANTIGRAVITY_ENABLED": "true",
                "ANTIGRAVITY_BIN": str(agy),
                "ANTIGRAVITY_ACCOUNT_NAME": "default",
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "conflicts with CODEX_ACCOUNTS"):
                    Config.from_env()
