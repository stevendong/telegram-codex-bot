from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Coroutine

from aiohttp import ClientSession, ClientTimeout, web

from .agent_service import AgentService, TurnResult, normalize_agent_name
from .bot import _format_duration, format_status, parse_command
from .state import StateStore
from .wecom_api import (
    CALLBACK_PATH,
    WeComAPI,
    WeComCallbackConfig,
    WeComConfig,
    WeComError,
    decrypt_callback,
    parse_xml,
    valid_user_id,
)

LOG = logging.getLogger(__name__)
HELP = """Codex · 企业微信

直接发送文字开始或继续当前 Agent 的对话。
/agents — 查看 Agent
/agent <名称> — 切换 Agent
/newagent <名称> [账号] — 创建并切换到独立 Agent
/status — 查看当前 Agent 的状态与账号额度
/clear — 为当前 Agent 开启新会话
/stop [名称] — 中止任务
/help — 显示帮助"""


@dataclass(frozen=True, slots=True)
class _TaskCard:
    user_id: str
    agent: str
    turn: asyncio.Task[TurnResult]


def _button_card(
    task_id: str, title: str, description: str, buttons: list[tuple[str, str, int]],
) -> dict[str, Any]:
    return {
        "card_type": "button_interaction",
        "task_id": task_id,
        "main_title": {"title": title, "desc": description},
        "button_list": [{"text": label, "key": key, "style": style} for label, key, style in buttons],
    }


def _decrypt_request(config: WeComCallbackConfig, request: web.Request, encrypted: str) -> bytes:
    return decrypt_callback(
        config, encrypted, request.query["msg_signature"],
        request.query["timestamp"], request.query["nonce"],
    )


def make_verification_app(config: WeComCallbackConfig) -> web.Application:
    async def verify_url(request: web.Request) -> web.Response:
        try:
            data = _decrypt_request(config, request, request.query["echostr"])
        except (KeyError, ValueError):
            raise web.HTTPForbidden() from None
        return web.Response(body=data, content_type="text/plain")

    app = web.Application(client_max_size=64 * 1024, handler_args={"auto_decompress": False})
    app.router.add_get(CALLBACK_PATH, verify_url, allow_head=False)
    return app


class WeComBot:
    def __init__(
        self, config: WeComConfig, state: StateStore, service: AgentService, api: WeComAPI,
    ):
        self.config = config
        self.state = state
        self.service = service
        self.api = api
        self.tasks: set[asyncio.Task[None]] = set()
        self.task_cards: dict[str, _TaskCard] = {}

    def make_app(self) -> web.Application:
        app = make_verification_app(self.config.callback)
        app.router.add_post(CALLBACK_PATH, self.callback)
        return app

    async def callback(self, request: web.Request) -> web.Response:
        if request.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise web.HTTPUnsupportedMediaType()
        try:
            encrypted = parse_xml(await request.read()).findtext("Encrypt", "")
            data = _decrypt_request(self.config.callback, request, encrypted)
            message = parse_xml(data)
        except (KeyError, ValueError):
            raise web.HTTPForbidden() from None

        corp_id = self.config.callback.corp_id
        if (
            message.findtext("ToUserName") != corp_id
            or message.findtext("AgentID") != str(self.config.agent_id)
        ):
            raise web.HTTPForbidden()
        if message.findtext("ChatId"):
            return web.Response(text="")
        sender = message.findtext("FromUserName", "")
        if not valid_user_id(sender) or sender.lower() not in self.config.allowed_users:
            return web.Response(text="")
        if len(self.tasks) >= 64:
            raise web.HTTPServiceUnavailable()
        state_user = f"wecom:{corp_id}:{self.config.agent_id}:{sender.lower()}"
        kind = message.findtext("MsgType")
        if kind == "text":
            text = message.findtext("Content", "").strip()
            message_id = message.findtext("MsgId", "")
            if text and re.fullmatch(r"[0-9]{1,32}", message_id) and self.state.accept_wecom_message(
                state_user, message_id, int(time.time()),
            ):
                self._schedule(self.handle_text(state_user, sender, text))
        elif kind == "event" and message.findtext("Event") == "template_card_event":
            task_id = message.findtext("TaskId", "")
            action = message.findtext("EventKey", "")
            response_code = message.findtext("ResponseCode", "")
            if (
                message.findtext("CardType") == "button_interaction"
                and re.fullmatch(r"[a-f0-9]{24}", task_id)
                and 1 <= len(action) <= 40
                and 1 <= len(response_code) <= 512
            ):
                event_id = hashlib.sha256(response_code.encode()).hexdigest()
                if self.state.accept_wecom_message(state_user, f"card-{event_id}", int(time.time())):
                    self._schedule(self.handle_card_action(state_user, sender, task_id, action))
        # Acknowledge independently of Codex runtime and deliver the answer via message/send.
        return web.Response(text="")

    def _schedule(self, handler: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(handler)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def handle_text(self, state_user: str, recipient: str, text: str) -> None:
        try:
            default_account = self.service.config.default_account
            self.state.ensure_account_agents(state_user, self.service.account_aliases(), default_account)
            name = self.state.get_active_name(state_user)
            agent = self.state.get_agent(state_user, name) or {}
            account = str(agent.get("account") or default_account)
            command = parse_command(text)
            if command and command[0] in {"help", "start"}:
                card = _button_card(
                    secrets.token_hex(12), "Codex", "发送文字开始对话，或选择一个操作。",
                    [("切换 Agent", "agents", 1), ("查看状态", "status", 2)],
                )
                await self.send_text(recipient, HELP)
                await self.send_card(recipient, card)
                return
            if command == ("agents", []):
                await self.send_agent_cards(state_user, recipient)
                return
            if command:
                response = await self.handle_command(state_user, name, agent, account, *command)
            else:
                response = await self.run_prompt(state_user, recipient, name, text)
        except (ValueError, KeyError) as exc:
            response = f"操作失败：{exc}"
        except Exception:
            LOG.exception("WeCom conversation failed")
            response = "执行失败，请查看服务器日志。"
        await self.send_text(recipient, response)

    async def send_agent_cards(self, user_id: str, recipient: str) -> None:
        current, agents = self.state.list_agents(user_id)
        names = list(agents)
        await self.send_text(recipient, "\n".join([
            f"当前：{current}",
            *(f"{index}. {name}" for index, name in enumerate(names, 1)),
            "用 /agent <名称> 切换。",
        ]))
        for index in range(0, len(names), 6):
            choices = names[index:index + 6]
            labels = [(f"{offset}. {name}", name) for offset, name in enumerate(choices, index + 1)]
            card = _button_card(
                secrets.token_hex(12), "切换 Agent", f"当前：{current}",
                [(label[:10], f"agent:{name}", 1 if name == current else 2) for label, name in labels],
            )
            card["horizontal_content_list"] = [
                {"keyname": str(offset), "value": name}
                for offset, name in enumerate(choices, index + 1)
            ]
            await self.send_card(recipient, card)

    async def run_prompt(self, user_id: str, recipient: str, name: str, text: str) -> str:
        task_id = secrets.token_hex(12)
        turn = asyncio.create_task(self.service.run_turn(user_id, name, text))
        self.task_cards[task_id] = _TaskCard(user_id, name, turn)
        card = _button_card(
            task_id, "Codex 任务", f"Agent：{name}",
            [("查看进度", "progress", 1), ("中止任务", "stop", 2)],
        )
        code = None
        status = "执行失败"
        try:
            code = await self.send_card(recipient, card, f"Agent {name} 已接收任务。可发送 /stop 中止。")
            result = await turn
            if result.status == "completed":
                status = "已完成"
                return result.text
            if result.status == "interrupted":
                status = "已中止"
                return f"任务已中止。\n\n{result.text}"
            return f"任务执行失败。\n\n{result.error or result.text}"
        finally:
            self.task_cards.pop(task_id, None)
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
            if code and not asyncio.current_task().cancelling():
                try:
                    await self.api.finish_card(recipient, code, status)
                except WeComError as exc:
                    LOG.warning("WeCom task card update failed: %s", exc)

    async def handle_card_action(self, user_id: str, recipient: str, task_id: str, action: str) -> None:
        if action in {"agents", "status"}:
            await self.handle_text(user_id, recipient, f"/{action}")
        elif action == "commands":
            await self.send_text(recipient, HELP)
        elif re.fullmatch(r"agent:[A-Za-z0-9._+@-]{1,32}", action):
            await self.handle_text(user_id, recipient, f"/agent {action.removeprefix('agent:')}")
        elif action in {"progress", "stop"}:
            task_card = self.task_cards.get(task_id)
            if not task_card or task_card.user_id != user_id or task_card.turn.done():
                await self.send_text(recipient, "这条任务已结束或卡片已过期。")
                return
            try:
                if action == "stop":
                    stopped = await self.service.stop_agent(user_id, task_card.agent, task=task_card.turn)
                    response = "已请求中止这条任务。" if stopped else "这条任务尚未开始或已结束。"
                else:
                    progress = self.service.get_turn_progress(user_id, task_card.agent, task=task_card.turn)
                    response = self.format_progress(task_card.agent, progress)
            except Exception:
                LOG.exception("WeCom task card action failed")
                response = "任务操作失败，请稍后重试。"
            await self.send_text(recipient, response)

    @staticmethod
    def format_progress(name: str, progress: dict[str, Any] | None) -> str:
        if not progress:
            return f"Agent {name} 正在排队。"
        lines = [f"Agent {name}", str(progress.get("stage") or "正在处理")]
        if progress.get("detail"):
            lines.append(str(progress["detail"]))
        if progress.get("plan_total"):
            lines.append(f"计划进度 {progress['plan_completed']}/{progress['plan_total']}")
        lines.append(f"已完成 {progress['completed_items']} 项 · {_format_duration(progress['elapsed_seconds'])}")
        return "\n".join(lines)

    async def handle_command(
        self, user_id: str, name: str, agent: dict[str, Any], account: str,
        command: str, args: list[str],
    ) -> str:
        if command == "agent" and len(args) == 1:
            target = normalize_agent_name(args[0])
            self.state.set_active(user_id, target)
            return f"已切换到 Agent：{target}"
        if command == "newagent" and 1 <= len(args) <= 2:
            target_account = args[1].lower() if len(args) == 2 else account
            created = await self.service.create_agent(user_id, args[0], target_account)
            return f"已创建并切换到 Agent：{created}（账号：{target_account}）"
        if command == "status" and not args:
            status = await self.service.get_account_status(account)
            context = await self.service.get_agent_context(user_id, name)
            agent["effective_model"] = (
                agent.get("model") or self.service.default_model_for_account(account) or "账号默认模型"
            )
            return format_status(name, agent, status, context)
        if command == "clear" and not args:
            await self.service.clear_agent_context(user_id, name)
            return f"Agent {name} 已启动新会话。"
        if command == "stop" and len(args) <= 1:
            target = normalize_agent_name(args[0]) if args else name
            stopped = await self.service.stop_agent(user_id, target)
            return f"已请求停止 Agent：{target}" if stopped else f"Agent {target} 当前没有运行任务。"
        return HELP

    async def send_text(self, recipient: str, response: str) -> None:
        if not response:
            return
        try:
            await self.api.send_text(recipient, response)
            LOG.info("WeCom accepted a text reply")
        except WeComError as exc:
            LOG.error("WeCom reply failed: %s", exc)

    async def send_card(
        self, recipient: str, card: dict[str, Any], fallback: str | None = None,
    ) -> str | None:
        try:
            response_code = await self.api.send_card(recipient, card)
            LOG.info("WeCom accepted a template card (has update code: %s)", response_code is not None)
            return response_code
        except WeComError as exc:
            LOG.warning("WeCom card delivery failed: %s", exc)
            if fallback:
                await self.send_text(recipient, fallback)
            return None

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@asynccontextmanager
async def _serve_callback(
    app: web.Application, config: WeComCallbackConfig, *, verification_only: bool,
) -> AsyncIterator[None]:
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    await runner.setup()
    try:
        await web.TCPSite(runner, config.bind_host, config.bind_port).start()
        mode = "URL verification only" if verification_only else "messages enabled"
        LOG.info("WeCom callback listening at %s:%d%s (%s)", config.bind_host, config.bind_port, CALLBACK_PATH, mode)
        yield
    finally:
        await runner.cleanup()


@asynccontextmanager
async def serve_wecom(
    state: StateStore, service: AgentService, *, verification_only: bool = False,
) -> AsyncIterator[None]:
    if verification_only:
        callback = WeComCallbackConfig.from_env()
        async with _serve_callback(make_verification_app(callback), callback, verification_only=True):
            yield
        return
    config = WeComConfig.from_env()
    async with ClientSession(timeout=ClientTimeout(total=12)) as session:
        bot = WeComBot(config, state, service, WeComAPI(config, session))
        try:
            async with _serve_callback(bot.make_app(), config.callback, verification_only=False):
                yield
        finally:
            await bot.close()
