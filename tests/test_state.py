from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from telegram_codex_bot.state import StateStore


class StateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.json"
        self.state = StateStore(self.path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_default_agent_and_persistence(self) -> None:
        self.state.ensure_default(42)
        self.assertEqual(self.state.get_active_name(42), "main")
        self.state.update_agent(
            42, "main", thread_id="thr_1", effort="high", fast=True
        )

        reloaded = StateStore(self.path)
        self.assertEqual(reloaded.get_agent(42, "main")["thread_id"], "thr_1")
        self.assertIsNone(reloaded.get_agent(42, "main")["model"])
        self.assertEqual(reloaded.get_agent(42, "main")["effort"], "high")
        self.assertTrue(reloaded.get_agent(42, "main")["fast"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_switch_rename_and_detach(self) -> None:
        self.state.ensure_default(42)
        self.state.create_agent(42, "reviewer", "thr_2")
        self.assertEqual(self.state.get_active_name(42), "reviewer")
        self.state.rename_agent(42, "reviewer", "audit")
        self.assertEqual(self.state.get_active_name(42), "audit")
        removed = self.state.detach_agent(42, "audit")
        self.assertEqual(removed["thread_id"], "thr_2")

    def test_legacy_agents_default_to_fast_off(self) -> None:
        self.state.ensure_default(42)
        data = json.loads(self.path.read_text())
        del data["users"]["42"]["agents"]["main"]["fast"]
        self.path.write_text(json.dumps(data))
        self.assertFalse(StateStore(self.path).get_agent(42, "main")["fast"])

    def test_running_state_is_recovered_as_idle(self) -> None:
        self.state.ensure_default(42)
        self.state.update_agent(42, "main", status="running", active_turn_id="turn_1")
        reloaded = StateStore(self.path)
        agent = reloaded.get_agent(42, "main")
        self.assertEqual(agent["status"], "idle")
        self.assertIsNone(agent["active_turn_id"])

    def test_file_is_valid_json(self) -> None:
        self.state.ensure_default(42)
        with self.path.open(encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["version"], 1)

    def test_ensures_one_agent_per_account(self) -> None:
        self.state.ensure_account_agents(
            42,
            {
                "default": "silviafach",
                "account4": "kyaaliya13",
                "agentopt": "josephcunn",
            },
            "default",
        )
        active, agents = self.state.list_agents(42)
        self.assertEqual(active, "silviafach")
        self.assertEqual(
            {name: agent["account"] for name, agent in agents.items()},
            {
                "silviafach": "default",
                "kyaaliya13": "account4",
                "josephcunn": "agentopt",
            },
        )

    def test_migrates_primary_names_without_losing_thread(self) -> None:
        self.state.ensure_default(42)
        self.state.update_agent(42, "main", thread_id="thr_kept", model="gpt-test")
        self.state.ensure_account_agents(
            42, {"default": "silviafach"}, "default"
        )
        self.assertIsNone(self.state.get_agent(42, "main"))
        migrated = self.state.get_agent(42, "silviafach")
        self.assertEqual(migrated["thread_id"], "thr_kept")
        self.assertEqual(migrated["model"], "gpt-test")
        self.assertTrue(migrated["account_primary"])
        self.assertEqual(self.state.get_active_name(42), "silviafach")

    def test_prunes_removed_accounts_and_preserves_valid_active_agent(self) -> None:
        self.state.ensure_account_agents(
            42,
            {
                "account4": "account4",
                "agentopt": "josephcunn",
                "antigravity": "antigravity",
            },
            "account4",
        )
        self.state.set_active(42, "antigravity")
        self.state.update_agent(42, "antigravity", thread_id="thr_agy")

        self.state.ensure_account_agents(
            42,
            {
                "default": "kyaaliya13",
                "antigravity": "antigravity",
            },
            "default",
        )
        active, agents = self.state.list_agents(42)
        self.assertEqual(active, "antigravity")
        self.assertEqual(
            {name: agent["account"] for name, agent in agents.items()},
            {
                "kyaaliya13": "default",
                "antigravity": "antigravity",
            },
        )
        self.assertEqual(agents["antigravity"]["thread_id"], "thr_agy")

    def test_pruning_removed_active_account_falls_back_to_default_and_frees_alias(
        self,
    ) -> None:
        self.state.ensure_account_agents(
            42,
            {
                "account4": "kyaaliya13",
                "antigravity": "antigravity",
            },
            "account4",
        )
        self.state.set_active(42, "kyaaliya13")

        self.state.ensure_account_agents(
            42,
            {
                "default": "kyaaliya13",
                "antigravity": "antigravity",
            },
            "default",
        )
        active, agents = self.state.list_agents(42)
        self.assertEqual(active, "kyaaliya13")
        self.assertEqual(agents["kyaaliya13"]["account"], "default")
        self.assertEqual(set(agents), {"kyaaliya13", "antigravity"})
