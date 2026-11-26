from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from telegram_codex_bot.agent_service import AgentService
from telegram_codex_bot.antigravity_server import (
    AntigravityAppServer,
    parse_acp_models,
)
from telegram_codex_bot.app_server import AppServerError
from telegram_codex_bot.bot import _format_compact_usage, format_models, format_status
from telegram_codex_bot.state import StateStore

_SAMPLE_SESSION_RESULT: dict[str, Any] = {
    "sessionId": "sess-1",
    "models": {
        "currentModelId": "gemini-4-neon-high",
        "availableModels": [
            {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
            {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
            {"modelId": "gemini-4-neon-medium", "name": "Gemini 4 Neon (Medium)"},
            {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
            {"modelId": "claude-opus-5-5-low", "name": "Claude Opus 5.5 (Low)"},
            {"modelId": "claude-opus-5-5-medium", "name": "Claude Opus 5.5 (Medium)"},
            {"modelId": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
            {"modelId": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
        ],
    },
    "configOptions": [
        {
            "id": "model",
            "currentValue": "gemini-4-neon",
            "options": [
                {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                {"value": "claude-opus-5-5", "name": "Claude Opus 5.5"},
                {"value": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
            ],
        },
        {
            "id": "thought_level",
            "currentValue": "high",
            "options": [
                {"value": "low", "name": "Low"},
                {"value": "medium", "name": "Medium"},
                {"value": "high", "name": "High"},
                {"value": "xhigh", "name": "Extra"},
            ],
        },
    ],
    "_meta": {
        "antigravity": {
            "tier": {"name": "Google AI Pro", "id": "g1-pro-tier"},
        }
    },
}


class _FakeStdin:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def write(self, data: bytes) -> None:
        self.messages.append(json.loads(data))

    async def drain(self) -> None:
        return None


class _FakeProcess:
    def __init__(self) -> None:
        self.stdin = _FakeStdin()
        self.returncode = None


class AntigravityServerTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_acp_models_maps_efforts_and_defaults(self) -> None:
        models, default_model, default_effort = parse_acp_models(_SAMPLE_SESSION_RESULT)
        self.assertEqual(default_model, "gemini-4-neon")
        self.assertEqual(default_effort, "high")
        self.assertEqual(len(models), 3)

        neon = models[0]
        self.assertEqual(neon["model"], "gemini-4-neon")
        self.assertTrue(neon["isDefault"])
        self.assertEqual(neon["defaultReasoningEffort"], "high")
        self.assertEqual(
            [e["reasoningEffort"] for e in neon["supportedReasoningEfforts"]],
            ["low", "medium", "high", "xhigh"],
        )

        opus = models[1]
        self.assertEqual(opus["model"], "claude-opus-5-5")
        self.assertFalse(opus["isDefault"])
        self.assertEqual(
            [e["reasoningEffort"] for e in opus["supportedReasoningEfforts"]],
            ["low", "medium", "high"],
        )

        orch = models[2]
        self.assertEqual(orch["model"], "gemini-pro-orchestrator-neon")
        self.assertEqual(orch["supportedReasoningEfforts"], [])
        self.assertIsNone(orch["defaultReasoningEffort"])

    async def test_acp_notifications_translate_to_codex_events(self) -> None:
        server = AntigravityAppServer("/usr/bin/agy", Path("/data"))
        events: list[tuple[str, dict[str, Any]]] = []
        server.add_notification_handler(lambda m, p: events.append((m, p)))

        server._handle_acp_notification(  # noqa: SLF001
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {"sessionUpdate": "usage_update", "used": 1234, "size": 1048576},
                },
            }
        )
        server._handle_acp_notification(  # noqa: SLF001
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "name": "run_command",
                        "kind": "execute",
                        "args": {"toolSummary": "List files"},
                    },
                },
            }
        )
        server._handle_acp_notification(  # noqa: SLF001
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {"sessionUpdate": "tool_call_update", "status": "completed"},
                },
            }
        )
        server._handle_acp_notification(  # noqa: SLF001
            {
                "method": "session/update",
                "params": {
                    "sessionId": "s1",
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Hello from AGY"},
                    },
                },
            }
        )

        self.assertEqual(events[0][0], "thread/tokenUsage/updated")
        self.assertEqual(events[0][1]["tokenUsage"]["last"]["totalTokens"], 1234)
        self.assertEqual(events[0][1]["tokenUsage"]["modelContextWindow"], 1048576)
        self.assertEqual(events[1][0], "item/started")
        self.assertEqual(events[1][1]["item"]["type"], "commandExecution")
        self.assertEqual(events[2][0], "item/completed")
        self.assertEqual(events[3], ("item/agentMessage/delta", {"threadId": "s1", "delta": "Hello from AGY"}))

    async def test_turn_start_and_interrupt_with_agent_service(self) -> None:
        server = AntigravityAppServer("/usr/bin/agy", Path("/data"))
        server.process = _FakeProcess()  # type: ignore[assignment]
        server._ingest_session_metadata(_SAMPLE_SESSION_RESULT)  # noqa: SLF001

        acp_calls: list[tuple[str, dict[str, Any]]] = []
        prompt_started = asyncio.Event()
        prompt_finish = asyncio.Event()

        async def fake_acp_request(
            method: str, params: dict[str, Any] | None = None, *, timeout: float | None = 60
        ) -> dict[str, Any]:
            del timeout
            params = params or {}
            acp_calls.append((method, params))
            if method == "session/new":
                return dict(_SAMPLE_SESSION_RESULT)
            if method == "session/set_config_option":
                return {"configOptions": _SAMPLE_SESSION_RESULT["configOptions"]}
            if method == "session/prompt":
                server._handle_acp_notification(  # noqa: SLF001
                    {
                        "method": "session/update",
                        "params": {
                            "sessionId": params["sessionId"],
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": "All done!"},
                            },
                        },
                    }
                )
                prompt_started.set()
                await prompt_finish.wait()
                return {"stopReason": "end_turn"}
            raise AssertionError(f"Unexpected ACP method: {method}")

        server._acp_request = fake_acp_request  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as temp:
            state = StateStore(Path(temp) / "state.json")
            state.ensure_account_agents(42, {"antigravity": "antigravity"}, "antigravity")
            config = SimpleNamespace(
                max_parallel_turns=4,
                default_account="antigravity",
                codex_model="gpt-5-codex",
                antigravity_model=None,
                codex_cwd=Path(temp),
                codex_sandbox="danger-full-access",
                turn_timeout_seconds=30,
            )
            service = AgentService(config, state, {"antigravity": server})
            self.assertTrue(service.is_antigravity_account("antigravity"))
            self.assertIsNone(service.default_model_for_account("antigravity"))

            await service.set_agent_model(42, "antigravity", "claude-opus-5-5")
            await service.set_agent_effort(42, "antigravity", "medium")

            prompt_finish.set()
            result = await service.run_turn(42, "antigravity", "say hi")
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.text, "All done!")

            methods = [m for m, _ in acp_calls]
            self.assertIn("session/new", methods)
            self.assertIn("session/set_config_option", methods)
            self.assertIn("session/prompt", methods)

            with self.assertRaises(AppServerError):
                await server.request("thread/fork", {"threadId": "sess-1"})

    def test_status_and_models_formatting_for_antigravity(self) -> None:
        status_text = format_status(
            "antigravity",
            {
                "account": "antigravity",
                "model": "gemini-4-neon",
                "effort": "medium",
                "status": "idle",
                "thread_id": "sess-1",
            },
            {
                "name": "antigravity",
                "logged_in": True,
                "type": "antigravity",
                "plan_type": "Google AI Pro",
            },
            {"used_tokens": 10000, "window_tokens": 1048576},
        )
        self.assertIn("账号：antigravity（Antigravity）", status_text)
        self.assertIn("已登录（Antigravity / Google AI Pro）", status_text)
        self.assertNotIn("Fast 模式", status_text)
        self.assertNotIn("Reset 重置卡", status_text)

        self.assertEqual(
            _format_compact_usage({"provider": "antigravity", "tier": "Google AI Pro"}),
            "Antigravity（Google AI Pro）",
        )

        models, _, _ = parse_acp_models(_SAMPLE_SESSION_RESULT)
        models_text, _ = format_models(
            "antigravity", "antigravity", models, "gemini-4-neon", "medium", provider="antigravity"
        )
        self.assertIn("账号：antigravity（Antigravity）", models_text)
