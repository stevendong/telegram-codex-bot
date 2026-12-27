from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from aiohttp import ClientSession, ClientTimeout, web

from .agent_service import AgentService, normalize_agent_name
from .bot import format_status, parse_command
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
        if message.findtext("MsgType") != "text" or message.findtext("ChatId"):
            return web.Response(text="")
        sender = message.findtext("FromUserName", "")
        if not valid_user_id(sender) or sender.lower() not in self.config.allowed_users:
            return web.Response(text="")
        text = message.findtext("Content", "").strip()
        message_id = message.findtext("MsgId", "")
        if not text or not re.fullmatch(r"[0-9]{1,32}", message_id):
            return web.Response(text="")
        if len(self.tasks) >= 64:
            raise web.HTTPServiceUnavailable()
        state_user = f"wecom:{corp_id}:{self.config.agent_id}:{sender.lower()}"
        if self.state.accept_wecom_message(state_user, message_id, int(time.time())):
            task = asyncio.create_task(self.handle_text(state_user, sender, text))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        # Acknowledge independently of Codex runtime and deliver the answer via message/send.
        return web.Response(text="")

    async def handle_text(self, state_user: str, recipient: str, text: str) -> None:
        try:
            default_account = self.service.config.default_account
            self.state.ensure_account_agents(state_user, self.service.account_aliases(), default_account)
            name = self.state.get_active_name(state_user)
            agent = self.state.get_agent(state_user, name) or {}
            account = str(agent.get("account") or default_account)
            command = parse_command(text)
            if command:
                response = await self.handle_command(state_user, name, agent, account, *command)
            else:
                turn = asyncio.create_task(self.service.run_turn(state_user, name, text))
                try:
                    await self.send_text(recipient, f"Agent {name} 已接收任务。可发送 /stop 中止。")
                    result = await turn
                finally:
                    if not turn.done():
                        turn.cancel()
                        await asyncio.gather(turn, return_exceptions=True)
                if result.status == "completed":
                    response = result.text
                elif result.status == "interrupted":
                    response = f"任务已中止。\n\n{result.text}"
                else:
                    response = f"任务执行失败。\n\n{result.error or result.text}"
        except (ValueError, KeyError) as exc:
            response = f"操作失败：{exc}"
        except Exception:
            LOG.exception("WeCom conversation failed")
            response = "执行失败，请查看服务器日志。"
        await self.send_text(recipient, response)

    async def handle_command(
        self, user_id: str, name: str, agent: dict[str, Any], account: str,
        command: str, args: list[str],
    ) -> str:
        if command in {"start", "help"}:
            return HELP
        if command == "agents" and not args:
            _, agents = self.state.list_agents(user_id)
            labels = [
                f"{'●' if label == name else '○'} {label}（{info['account']}）"
                for label, info in agents.items()
            ]
            return "\n".join([*labels, "\n使用 /agent <名称> 切换。"])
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
        try:
            await self.api.send_text(recipient, response)
        except WeComError as exc:
            LOG.error("WeCom reply failed: %s", exc)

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
