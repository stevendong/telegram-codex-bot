from __future__ import annotations

import asyncio
import logging
import os
import signal
from contextlib import AsyncExitStack

from .agent_service import AgentService
from .antigravity_server import AntigravityAppServer
from .app_server import CodexAppServer, SSHCodexAppServer
from .bot import TelegramCodexBot
from .config import Config, _env_bool
from .state import StateStore
from .telegram_api import TelegramAPI, TelegramError

LOG = logging.getLogger(__name__)


async def async_main() -> None:
    config = Config.from_env()
    state = StateStore(config.state_file)
    apps: dict[str, CodexAppServer | AntigravityAppServer] = {
        name: CodexAppServer(config.codex_bin, config.codex_cwd, codex_home)
        for name, codex_home in config.codex_accounts.items()
    }
    if config.antigravity_bin:
        apps[config.antigravity_account_name] = AntigravityAppServer(
            config.antigravity_bin,
            config.codex_cwd,
            dangerously_skip_permissions=(
                config.codex_sandbox == "danger-full-access"
            ),
        )
    target = os.getenv("CODEX_SG_SSH", "").strip()
    if target:
        if "sg" in apps:
            raise ValueError("Account sg already configured")
        apps["sg"] = SSHCodexAppServer(
            target, os.getenv("CODEX_SG_BIN", "codex"), config.codex_cwd
        )
    sg_agy = os.getenv("ANTIGRAVITY_SG_BIN", "").strip()
    if sg_agy:
        if not target or "sg-agy" in apps:
            raise ValueError("ANTIGRAVITY_SG_BIN requires CODEX_SG_SSH and a free sg-agy alias")
        apps["sg-agy"] = AntigravityAppServer(
            sg_agy, config.codex_cwd, ssh_target=target,
            dangerously_skip_permissions=config.codex_sandbox == "danger-full-access",
        )
    service = AgentService(config, state, apps)
    telegram = TelegramAPI(config.telegram_token)
    bot = TelegramCodexBot(config, state, service, telegram)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        await asyncio.gather(*(app.start() for app in apps.values() if not getattr(app, "remote", False)))
    except Exception:
        await asyncio.gather(
            *(app.close() for app in apps.values()), return_exceptions=True
        )
        raise
    try:
        account_aliases = await service.load_account_aliases()
        for user_id in config.allowed_user_ids:
            state.ensure_account_agents(
                user_id, account_aliases, config.default_account
            )
        try:
            await telegram.configure_command_menu(bot.command_menu(public=True))
        except TelegramError:
            LOG.exception("Could not update Telegram command menu")
        for user_id in config.allowed_user_ids:
            try:
                await telegram.call("setMyCommands", {
                    "commands": bot.command_menu(),
                    "scope": {"type": "chat", "chat_id": user_id},
                })
            except TelegramError:
                LOG.exception("Could not update private Agent menu")
        async with AsyncExitStack() as transports:
            wecom_enabled = _env_bool("WECOM_ENABLED")
            if wecom_enabled or _env_bool("WECOM_VERIFY_ONLY"):
                try:
                    from .wecom_bot import serve_wecom

                    await transports.enter_async_context(
                        serve_wecom(state, service, verification_only=not wecom_enabled)
                    )
                except (ImportError, ValueError, OSError) as exc:
                    LOG.error("Could not start WeCom callback: %s", exc)
            await bot.run(stop_event)
    finally:
        await asyncio.gather(
            *(app.close() for app in apps.values()), return_exceptions=True
        )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(async_main())
    except (ValueError, OSError) as exc:
        raise SystemExit(f"Configuration/startup error: {exc}") from exc


if __name__ == "__main__":
    main()
