from __future__ import annotations

import asyncio
import base64
import hashlib
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree

if find_spec("aiohttp") is None or find_spec("cryptography") is None:
    raise unittest.SkipTest("WeCom integration dependencies are optional")

from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from telegram_codex_bot.agent_service import TurnResult
from telegram_codex_bot.state import StateStore
from telegram_codex_bot.wecom_api import (
    CALLBACK_PATH, WeComAPI, WeComCallbackConfig, WeComConfig, WeComError, split_utf8,
)
from telegram_codex_bot.wecom_bot import HELP, WeComBot, make_verification_app


class WeComTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.state = StateStore(Path(workspace.name) / "state.json")
        self.callback_config = WeComCallbackConfig(
            "ww-test", "callbacktoken", b"k" * 32, "127.0.0.1", 8766,
        )
        self.config = WeComConfig(self.callback_config, 1000001, "app-secret", frozenset({"member"}))
        self.service = SimpleNamespace(
            config=SimpleNamespace(default_account="default"),
            account_aliases=Mock(return_value={"default": "main"}),
            run_turn=AsyncMock(return_value=TurnResult("completed", "回复")),
            stop_agent=AsyncMock(return_value=True),
            get_turn_progress=Mock(return_value={
                "stage": "正在运行命令", "plan_total": 2, "plan_completed": 1,
                "completed_items": 3, "elapsed_seconds": 8,
            }),
        )
        self.api = SimpleNamespace(
            send_text=AsyncMock(), send_card=AsyncMock(return_value="sent-code"), finish_card=AsyncMock(),
        )
        self.bot = WeComBot(self.config, self.state, self.service, self.api)
        self.client = TestClient(TestServer(self.bot.make_app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.bot.close)
        self.addAsyncCleanup(self.client.close)

    def encrypted(self, plain: bytes, recipient: str | None = None):
        raw = b"r" * 16 + len(plain).to_bytes(4, "big") + plain
        raw += (recipient or self.callback_config.corp_id).encode()
        padder = padding.PKCS7(256).padder()
        key = self.callback_config.aes_key
        encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
        data = encryptor.update(padder.update(raw) + padder.finalize()) + encryptor.finalize()
        encrypted = base64.b64encode(data).decode()
        timestamp, nonce = str(int(time.time())), "1234"
        signed = "".join(sorted((self.callback_config.token, timestamp, nonce, encrypted)))
        return encrypted, {"timestamp": timestamp, "nonce": nonce,
                           "msg_signature": hashlib.sha1(signed.encode()).hexdigest()}

    async def post(self, **fields):
        message = ElementTree.Element("xml")
        values = {
            "ToUserName": self.callback_config.corp_id, "MsgType": "text", "FromUserName": "Member",
            "Content": "测试", "MsgId": "123", "AgentID": str(self.config.agent_id),
            **fields,
        }
        for name, value in values.items():
            ElementTree.SubElement(message, name).text = value
        encrypted, params = self.encrypted(ElementTree.tostring(message, encoding="utf-8"))
        return await self.client.post(CALLBACK_PATH, params=params, data=f"<xml><Encrypt>{encrypted}</Encrypt></xml>")

    async def press(self, card, key, **fields):
        return await self.post(
            MsgType="event", Event="template_card_event", CardType="button_interaction",
            TaskId=card["task_id"], EventKey=key, **fields,
        )

    async def test_url_verification_checks_signature_and_recipient(self):
        encoded, params = self.encrypted(b"exact challenge")
        response = await self.client.get(CALLBACK_PATH, params={"echostr": encoded, **params})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b"exact challenge")
        response = await self.client.get(CALLBACK_PATH, params={"echostr": encoded, **params, "nonce": "different"})
        self.assertEqual(response.status, 403)
        encoded, params = self.encrypted(b"challenge", recipient="another-corp")
        response = await self.client.get(CALLBACK_PATH, params={"echostr": encoded, **params})
        self.assertEqual(response.status, 403)

    async def test_verification_only_requires_no_message_credentials_and_rejects_posts(self):
        with patch.dict("os.environ", {
            "WECOM_CORP_ID": self.callback_config.corp_id,
            "WECOM_CALLBACK_TOKEN": self.callback_config.token,
            "WECOM_ENCODING_AES_KEY": base64.b64encode(self.callback_config.aes_key).decode()[:-1],
        }, clear=True):
            config = WeComCallbackConfig.from_env()
        encoded, params = self.encrypted(b"setup challenge")
        async with TestClient(TestServer(make_verification_app(config))) as client:
            response = await client.get(CALLBACK_PATH, params={"echostr": encoded, **params})
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), b"setup challenge")
            self.assertEqual((await client.post(CALLBACK_PATH, data="<xml/>")).status, 405)

    async def test_text_callback_and_dedup_across_reload(self):
        release = asyncio.Event()

        async def run_turn(*args):
            await release.wait()
            return TurnResult("completed", "回复")

        self.service.run_turn.side_effect = run_turn
        response = await self.post()
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b"")
        pending_turn, = self.bot.tasks
        self.bot.state = StateStore(self.state.path)
        self.assertEqual((await self.post()).status, 200)
        self.assertEqual(self.bot.tasks, {pending_turn})
        self.assertEqual((await self.post(Content="/stop", MsgId="124")).status, 200)
        await asyncio.gather(*(self.bot.tasks - {pending_turn}))
        user_key = "wecom:ww-test:1000001:member"
        self.service.stop_agent.assert_awaited_once_with(user_key, "main")
        release.set()
        await pending_turn
        self.service.run_turn.assert_awaited_once_with(user_key, "main", "测试")
        self.api.send_text.assert_awaited_with("Member", "回复")
        self.api.finish_card.assert_awaited_once_with("Member", "sent-code", "已完成")
        self.assertEqual(self.state.list_agents(123), (None, {}))

    async def test_card_stop_matches_only_the_original_task_and_dedups_clicks(self):
        release = asyncio.Event()

        async def run_turn(*args):
            await release.wait()
            return TurnResult("interrupted", "回复")

        self.service.run_turn.side_effect = run_turn
        self.assertEqual((await self.post()).status, 200)
        pending, = self.bot.tasks
        card = self.api.send_card.await_args.args[1]
        task_card = self.bot.task_cards[card["task_id"]]

        self.assertEqual((await self.press(card, "progress", ResponseCode="progress-click")).status, 200)
        await asyncio.gather(*(self.bot.tasks - {pending}))
        self.service.get_turn_progress.assert_called_once_with(task_card.user_id, "main", task=task_card.turn)
        self.assertIn("计划进度 1/2", self.api.send_text.await_args.args[1])

        self.assertEqual((await self.press(card, "stop", ResponseCode="outsider", FromUserName="outsider")).status, 200)
        self.service.stop_agent.assert_not_called()

        self.assertEqual((await self.press(card, "stop", ResponseCode="click-code")).status, 200)
        await asyncio.gather(*(self.bot.tasks - {pending}))
        self.service.stop_agent.assert_awaited_once_with(task_card.user_id, "main", task=task_card.turn)
        self.assertEqual((await self.press(card, "stop", ResponseCode="click-code")).status, 200)
        self.assertEqual(self.bot.tasks, {pending})

        release.set()
        await pending
        self.assertEqual((await self.press(card, "stop", ResponseCode="expired-click")).status, 200)
        await asyncio.gather(*self.bot.tasks)
        self.assertEqual(self.service.stop_agent.await_count, 1)
        self.api.finish_card.assert_awaited_once_with("Member", "sent-code", "已中止")
        self.api.send_text.assert_awaited_with("Member", "这条任务已结束或卡片已过期。")

    async def test_help_card_opens_the_agent_picker_and_selects_an_agent(self):
        self.assertEqual((await self.post(Content="/help")).status, 200)
        await asyncio.gather(*self.bot.tasks)
        self.api.send_text.assert_awaited_once_with("Member", HELP)
        user_key = "wecom:ww-test:1000001:member"
        self.state.create_agent(user_key, "another")
        menu = self.api.send_card.await_args.args[1]
        self.assertEqual((await self.press(menu, "agents", ResponseCode="agent-picker")).status, 200)
        await asyncio.gather(*self.bot.tasks)
        picker = self.api.send_card.await_args.args[1]
        self.assertIn("agent:main", [option["key"] for option in picker["button_list"]])
        self.assertEqual((await self.press(picker, "agent:main", ResponseCode="select-main")).status, 200)
        await asyncio.gather(*self.bot.tasks)
        self.assertEqual(self.state.get_active_name(user_key), "main")

    async def test_help_text_is_sent_once_when_template_card_fails(self):
        self.api.send_card.side_effect = WeComError("Card unavailable")
        with self.assertLogs("telegram_codex_bot.wecom_bot", level="WARNING"):
            self.assertEqual((await self.post(Content="/help")).status, 200)
            await asyncio.gather(*self.bot.tasks)
        self.api.send_text.assert_awaited_once_with("Member", HELP)

    async def test_template_card_payload_and_update(self):
        client = WeComAPI(self.config, None)
        client._request = AsyncMock(side_effect=[
            {"errcode": 0, "access_token": "token", "expires_in": 7200},
            {"errcode": 0, "response_code": "card-code"},
            {"errcode": 0},
        ])
        card = {"card_type": "button_interaction", "task_id": "card-id"}
        self.assertEqual(await client.send_card("Member", card), "card-code")
        await client.finish_card("Member", "card-code", "已完成")
        send, update = client._request.await_args_list[1:]
        self.assertEqual(send.args, ("POST", "message/send"))
        self.assertEqual(send.kwargs["json"], {
            "touser": "Member", "agentid": 1000001, "msgtype": "template_card", "template_card": card,
        })
        self.assertEqual(update.args, ("POST", "message/update_template_card"))
        self.assertEqual(update.kwargs["json"], {
            "userids": ["Member"], "agentid": 1000001, "response_code": "card-code",
            "button": {"replace_name": "已完成"},
        })

    async def test_allowlist_and_application_isolation(self):
        self.assertEqual((await self.post(FromUserName="outsider")).status, 200)
        self.assertEqual((await self.post(FromUserName="@all")).status, 200)
        self.assertEqual((await self.post(ChatId="group")).status, 200)
        self.assertEqual((await self.post(AgentID="1000002")).status, 403)
        self.assertEqual((await self.post(ToUserName="another-corp")).status, 403)
        self.assertEqual((await self.client.post(CALLBACK_PATH, data=b"<!DOCTYPE xml><xml/>")).status, 403)
        self.service.run_turn.assert_not_called()
        self.api.send_text.assert_not_called()

    async def test_api_token_refresh_and_utf8_byte_limit(self):
        client = WeComAPI(self.config, None)
        client._request = AsyncMock(side_effect=[
            {"errcode": 0, "access_token": "first", "expires_in": 7200},
            {"errcode": 42001},
            {"errcode": 0, "access_token": "second", "expires_in": 7200},
            {"errcode": 0},
            {"errcode": 0},
        ])
        text = "回复🙂" * 300
        parts = list(split_utf8(text))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(len(part.encode()) <= 2048 for part in parts))
        self.assertEqual(list(split_utf8("第一段\n\n下一段", 13)), ["第一段\n\n", "下一段"])
        await client.send_text("Member", text)
        calls = client._request.await_args_list
        self.assertEqual(calls[1].kwargs["params"], {"access_token": "first"})
        self.assertEqual(calls[3].kwargs["params"], {"access_token": "second"})
        self.assertEqual(calls[4].kwargs["json"]["text"]["content"], parts[1])
