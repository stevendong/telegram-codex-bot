from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .app_server import APP_SERVER_STREAM_LIMIT, AppServerError, ssh_command

LOG = logging.getLogger(__name__)
NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None] | None]

_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_QUOTA_WINDOW_ORDER = ("5h", "weekly")


def parse_acp_usage_quota(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse `agy -p /usage --output-format json` into normalized quota groups."""
    data = (payload.get("command") or {}).get("data") or {}
    raw_groups = data.get("groups") or []
    groups: list[dict[str, Any]] = []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        name = str(raw_group.get("name") or "").strip()
        if not name:
            continue
        buckets: list[dict[str, Any]] = []
        for bucket in raw_group.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            window = str(bucket.get("window") or bucket.get("name") or "").strip()
            fraction = bucket.get("remaining_fraction")
            if not isinstance(fraction, (int, float)):
                continue
            remaining = max(0, min(100, round(float(fraction) * 100)))
            used = max(0, 100 - remaining)
            resets_at: int | None = None
            raw_reset = bucket.get("reset_time")
            if isinstance(raw_reset, str) and raw_reset.strip():
                try:
                    dt = datetime.fromisoformat(raw_reset.strip().replace("Z", "+00:00"))
                    ts = int(dt.timestamp())
                    if ts > 0:
                        resets_at = ts
                except ValueError:
                    pass
            buckets.append(
                {
                    "window": window,
                    "remaining_percent": remaining,
                    "used_percent": used,
                    "resets_at": resets_at,
                }
            )
        buckets.sort(
            key=lambda b: (
                _QUOTA_WINDOW_ORDER.index(b["window"])
                if b["window"] in _QUOTA_WINDOW_ORDER
                else 99,
                b["window"],
            )
        )
        if buckets:
            groups.append({"name": name, "buckets": buckets})
    return groups


def parse_acp_models(
    session_result: dict[str, Any],
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    """Convert ACP session/new configOptions + availableModels into Codex model/list format.

    Returns (models, default_model_id, default_effort).
    """
    config_options = session_result.get("configOptions") or []
    model_option = next(
        (
            opt
            for opt in config_options
            if isinstance(opt, dict) and opt.get("id") == "model"
        ),
        None,
    )
    thought_option = next(
        (
            opt
            for opt in config_options
            if isinstance(opt, dict) and opt.get("id") == "thought_level"
        ),
        None,
    )
    default_model = (
        str(model_option.get("currentValue") or "").strip() or None
        if isinstance(model_option, dict)
        else None
    )
    default_effort = (
        str(thought_option.get("currentValue") or "").strip() or None
        if isinstance(thought_option, dict)
        else None
    )

    available_models = (session_result.get("models") or {}).get("availableModels") or []
    available_ids = [
        str(item.get("modelId") or "").strip()
        for item in available_models
        if isinstance(item, dict) and item.get("modelId")
    ]

    entries: list[dict[str, Any]] = []
    options = (
        model_option.get("options") or []
        if isinstance(model_option, dict)
        else []
    )
    if options:
        for opt in options:
            if not isinstance(opt, dict):
                continue
            model_id = str(opt.get("value") or "").strip()
            if not model_id:
                continue
            display_name = str(opt.get("name") or model_id).strip()
            prefix = f"{model_id}-"
            raw_efforts: list[str] = []
            for avail in available_ids:
                if avail.startswith(prefix):
                    suffix = avail[len(prefix) :].strip()
                    if suffix and suffix not in raw_efforts:
                        raw_efforts.append(suffix)
            efforts = sorted(
                raw_efforts,
                key=lambda val: (
                    _EFFORT_ORDER.index(val) if val in _EFFORT_ORDER else 99,
                    val,
                ),
            )
            model_default_effort: str | None = None
            if efforts:
                if default_effort and default_effort in efforts:
                    model_default_effort = default_effort
                elif "medium" in efforts:
                    model_default_effort = "medium"
                else:
                    model_default_effort = efforts[0]
            entries.append(
                {
                    "id": model_id,
                    "model": model_id,
                    "displayName": display_name,
                    "isDefault": model_id == default_model,
                    "defaultReasoningEffort": model_default_effort,
                    "supportedReasoningEfforts": [
                        {"reasoningEffort": eff} for eff in efforts
                    ],
                    "additionalSpeedTiers": [],
                }
            )
    else:
        current_model_id = str(
            (session_result.get("models") or {}).get("currentModelId") or ""
        ).strip() or None
        default_model = default_model or current_model_id
        for item in available_models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("modelId") or "").strip()
            if not model_id:
                continue
            display_name = str(item.get("name") or model_id).strip()
            entries.append(
                {
                    "id": model_id,
                    "model": model_id,
                    "displayName": display_name,
                    "isDefault": model_id == default_model,
                    "defaultReasoningEffort": None,
                    "supportedReasoningEfforts": [],
                    "additionalSpeedTiers": [],
                }
            )

    return entries, default_model, default_effort


class AntigravityAppServer:
    """Adapter presenting Antigravity CLI (`agy acp`) with the CodexAppServer interface."""

    provider = "antigravity"

    def __init__(
        self,
        agy_bin: str,
        cwd: Path,
        *,
        dangerously_skip_permissions: bool = True,
        ssh_target: str | None = None,
    ):
        self.ssh_target = ssh_target
        self.remote = bool(ssh_target)
        self._connect_lock = asyncio.Lock()
        self.agy_bin = agy_bin
        self.cwd = cwd
        self.dangerously_skip_permissions = dangerously_skip_permissions
        self.process: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: list[NotificationHandler] = []
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._turn_tasks: dict[str, asyncio.Task[None]] = {}
        self._models_cache: list[dict[str, Any]] = []
        self._default_model: str | None = None
        self._default_effort: str | None = None
        self._tier_name: str | None = None
        self._session_state: dict[str, dict[str, Any]] = {}
        self._active_turn_ids: dict[str, str] = {}
        self._thinking_sessions: set[str] = set()

    def add_notification_handler(self, handler: NotificationHandler) -> None:
        self._handlers.append(handler)

    def _build_child_env(self) -> dict[str, str]:
        child_env = {key: value for key, value in os.environ.items() if not key.startswith("WECOM_")}
        agy_bin_dir = str(Path(self.agy_bin).expanduser().absolute().parent)
        current_path = child_env.get("PATH", "")
        path_parts = current_path.split(os.pathsep) if current_path else []
        if agy_bin_dir not in path_parts:
            child_env["PATH"] = os.pathsep.join([agy_bin_dir, *path_parts])
        return child_env

    def _command(self, *args: str) -> list[str]:
        argv = [self.agy_bin, *args]
        return ssh_command(self.ssh_target, self.cwd, argv) if self.ssh_target else argv

    async def _fetch_usage_quota(self, *, timeout: float = 20) -> list[dict[str, Any]]:
        proc = await asyncio.create_subprocess_exec(
            *self._command(
                "-p", "/usage", "--output-format", "json",
                "--print-timeout", f"{max(5, int(timeout))}s",
            ),
            cwd=self.cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_child_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout + 2
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise AppServerError("查询 Antigravity 额度超时")
        if proc.returncode != 0:
            err = stderr.decode(errors="replace").strip() or stdout.decode(
                errors="replace"
            ).strip()
            raise AppServerError(f"查询 Antigravity 额度失败：{err[:200]}")
        raw = stdout.decode(errors="replace").strip()
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AppServerError("Antigravity /usage 返回格式异常") from exc
        return parse_acp_usage_quota(payload)

    async def start(self) -> None:
        if self.process and self.process.returncode is None:
            return
        child_env = self._build_child_env()

        cmd = ["acp"]
        if self.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.append("--sandbox")

        self.process = await asyncio.create_subprocess_exec(
            *self._command(*cmd),
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=APP_SERVER_STREAM_LIMIT,
            env=child_env,
        )
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())
        await self._acp_request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {
                    "name": "telegram_codex_bot",
                    "version": __version__,
                },
            },
            timeout=30,
        )
        # Probe once to populate model catalog and tier metadata, then close probe session.
        try:
            probe = await self._acp_request(
                "session/new",
                {"cwd": str(self.cwd), "mcpServers": []},
                timeout=30,
            )
            self._ingest_session_metadata(probe)
            probe_sid = probe.get("sessionId")
            if probe_sid:
                try:
                    await self._acp_request(
                        "session/close", {"sessionId": str(probe_sid)}, timeout=10
                    )
                except Exception:
                    LOG.debug("Could not close probe ACP session %s", probe_sid)
        except Exception:
            LOG.warning("Initial Antigravity ACP metadata probe failed", exc_info=True)

    async def close(self) -> None:
        for task in list(self._turn_tasks.values()):
            if not task.done():
                task.cancel()
        if self._turn_tasks:
            await asyncio.gather(*self._turn_tasks.values(), return_exceptions=True)
            self._turn_tasks.clear()

        process = self.process
        if process and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
                await process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (self._reader_task, self._stderr_task) if task),
            return_exceptions=True,
        )
        self._fail_pending(AppServerError("Antigravity ACP server stopped"))

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 60,
    ) -> dict[str, Any]:
        if self.remote:
            async with self._connect_lock:
                if (not self.process or self.process.returncode is not None
                        or not self._reader_task or self._reader_task.done()):
                    await self.close()
                    self._session_state.clear()
                    self._models_cache.clear()
                    try:
                        await self.start()
                    except BaseException:
                        await self.close()
                        raise
        params = params or {}
        if method == "account/read":
            return {
                "account": {
                    "type": "antigravity",
                    "planType": self._tier_name,
                    "email": "",
                }
            }
        if method == "account/rateLimits/read":
            groups = await self._fetch_usage_quota(timeout=min(timeout, 20))
            return {
                "rateLimits": {
                    "provider": "antigravity",
                    "tier": self._tier_name,
                    "groups": groups,
                },
                "rateLimitResetCredits": {"availableCount": 0, "credits": []},
            }
        if method == "account/rateLimitResetCredit/consume":
            raise AppServerError("Antigravity 账号不支持 Codex reset 重置卡")
        if method == "model/list":
            if not self._models_cache:
                probe = await self._acp_request(
                    "session/new",
                    {"cwd": str(self.cwd), "mcpServers": []},
                    timeout=timeout,
                )
                self._ingest_session_metadata(probe)
                probe_sid = probe.get("sessionId")
                if probe_sid:
                    try:
                        await self._acp_request(
                            "session/close", {"sessionId": str(probe_sid)}, timeout=10
                        )
                    except Exception:
                        pass
            return {"data": list(self._models_cache), "nextCursor": None}
        if method == "thread/start":
            result = await self._acp_request(
                "session/new",
                {"cwd": str(params.get("cwd") or self.cwd), "mcpServers": []},
                timeout=timeout,
            )
            self._ingest_session_metadata(result)
            session_id = str(result["sessionId"])
            self._session_state[session_id] = {
                "model": self._default_model,
                "effort": self._default_effort,
            }
            if params.get("model"):
                await self._apply_session_config(
                    session_id, model=str(params["model"]), effort=None
                )
            return {"thread": {"id": session_id}}
        if method == "thread/resume":
            session_id = str(params["threadId"])
            result = await self._acp_request(
                "session/resume",
                {
                    "sessionId": session_id,
                    "cwd": str(params.get("cwd") or self.cwd),
                    "mcpServers": [],
                },
                timeout=timeout,
            )
            self._ingest_session_metadata(result)
            resumed_id = str(result.get("sessionId") or session_id)
            self._session_state[resumed_id] = self._extract_session_config(result)
            if params.get("model"):
                await self._apply_session_config(
                    resumed_id, model=str(params["model"]), effort=None
                )
            return {"thread": {"id": resumed_id}}
        if method == "thread/read":
            session_id = str(params["threadId"])
            listed = await self._acp_request("session/list", {}, timeout=timeout)
            sessions = listed.get("sessions") or []
            found = next(
                (
                    s
                    for s in sessions
                    if isinstance(s, dict) and str(s.get("sessionId") or "") == session_id
                ),
                None,
            )
            if found is None:
                # Fallback: verify via session/resume in case it's not in the first page.
                await self._acp_request(
                    "session/resume",
                    {"sessionId": session_id, "cwd": str(self.cwd), "mcpServers": []},
                    timeout=timeout,
                )
            return {"thread": {"id": session_id, "path": None}}
        if method == "thread/list":
            limit = int(params.get("limit") or 15)
            result = await self._acp_request("session/list", {}, timeout=timeout)
            sessions = result.get("sessions") or []
            data = []
            for item in sessions[:limit]:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("sessionId") or "").strip()
                if not sid:
                    continue
                data.append(
                    {
                        "id": sid,
                        "name": str(item.get("title") or sid),
                        "status": {"type": "idle"},
                        "updatedAt": item.get("updatedAt"),
                    }
                )
            return {"data": data}
        if method == "thread/fork":
            raise AppServerError("Antigravity 暂不支持分叉会话")
        if method == "thread/delete":
            raise AppServerError(
                "Antigravity 暂不支持永久删除会话，请使用 /deleteagent 移除别名"
            )
        if method == "turn/start":
            session_id = str(params["threadId"])
            model = params.get("model")
            effort = params.get("effort")
            await self._apply_session_config(
                session_id,
                model=str(model) if model else None,
                effort=str(effort) if effort else None,
            )
            prompt_blocks: list[dict[str, Any]] = []
            for item in params.get("input") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    prompt_blocks.append(
                        {"type": "text", "text": str(item.get("text") or "")}
                    )
            if not prompt_blocks:
                prompt_blocks = [{"type": "text", "text": ""}]
            turn_id = str(uuid.uuid4())
            self._active_turn_ids[session_id] = turn_id
            self._thinking_sessions.discard(session_id)
            self._emit("turn/started", {"threadId": session_id, "turn": {"id": turn_id}})
            task = asyncio.create_task(
                self._run_prompt_turn(session_id, turn_id, prompt_blocks)
            )
            self._turn_tasks[session_id] = task
            task.add_done_callback(
                lambda done_task, sid=session_id: (
                    self._turn_tasks.pop(sid, None)
                    if self._turn_tasks.get(sid) is done_task
                    else None
                )
            )
            return {"turn": {"id": turn_id}}
        if method == "turn/interrupt":
            session_id = str(params["threadId"])
            await self._acp_notify("session/cancel", {"sessionId": session_id})
            return {}
        raise AppServerError(f"Unsupported Antigravity RPC method: {method}")

    async def _run_prompt_turn(
        self,
        session_id: str,
        turn_id: str,
        prompt_blocks: list[dict[str, Any]],
    ) -> None:
        try:
            result = await self._acp_request(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt_blocks},
                timeout=None,
            )
            stop_reason = str(result.get("stopReason") or "end_turn")
            status = "interrupted" if stop_reason == "cancelled" else "completed"
            self._emit(
                "turn/completed",
                {"threadId": session_id, "turn": {"id": turn_id, "status": status}},
            )
        except asyncio.CancelledError:
            self._emit(
                "turn/completed",
                {
                    "threadId": session_id,
                    "turn": {"id": turn_id, "status": "interrupted"},
                },
            )
            raise
        except Exception as exc:
            LOG.exception("Antigravity session/prompt failed for %s", session_id)
            message = str(exc) or "Antigravity turn failed"
            self._emit(
                "error",
                {"threadId": session_id, "turnId": turn_id, "error": {"message": message}},
            )
            self._emit(
                "turn/completed",
                {
                    "threadId": session_id,
                    "turn": {
                        "id": turn_id,
                        "status": "failed",
                        "error": {"message": message},
                    },
                },
            )
        finally:
            if self._active_turn_ids.get(session_id) == turn_id:
                self._active_turn_ids.pop(session_id, None)
            self._thinking_sessions.discard(session_id)

    async def _apply_session_config(
        self,
        session_id: str,
        *,
        model: str | None,
        effort: str | None,
    ) -> None:
        state = self._session_state.setdefault(
            session_id,
            {"model": self._default_model, "effort": self._default_effort},
        )
        target_model = model or self._default_model
        if target_model and target_model != state.get("model"):
            res = await self._acp_request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": target_model},
                timeout=30,
            )
            state.update(self._extract_session_config(res))
            state["model"] = target_model

        model_info = next(
            (m for m in self._models_cache if m.get("model") == state.get("model")),
            None,
        )
        supported_efforts = [
            str(opt.get("reasoningEffort"))
            for opt in (model_info or {}).get("supportedReasoningEfforts") or []
            if isinstance(opt, dict) and opt.get("reasoningEffort")
        ]
        if supported_efforts:
            target_effort = effort or (model_info or {}).get("defaultReasoningEffort")
            if target_effort and target_effort in supported_efforts and target_effort != state.get("effort"):
                res = await self._acp_request(
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": "thought_level",
                        "value": target_effort,
                    },
                    timeout=30,
                )
                state.update(self._extract_session_config(res))
                state["effort"] = target_effort

    def _ingest_session_metadata(self, result: dict[str, Any]) -> None:
        models, default_model, default_effort = parse_acp_models(result)
        if models:
            self._models_cache = models
        if default_model:
            self._default_model = default_model
        if default_effort:
            self._default_effort = default_effort
        tier = ((result.get("_meta") or {}).get("antigravity") or {}).get("tier") or {}
        if isinstance(tier, dict) and tier.get("name"):
            self._tier_name = str(tier["name"])

    @staticmethod
    def _extract_session_config(result: dict[str, Any]) -> dict[str, Any]:
        extracted: dict[str, Any] = {}
        for opt in result.get("configOptions") or []:
            if not isinstance(opt, dict):
                continue
            if opt.get("id") == "model" and opt.get("currentValue"):
                extracted["model"] = str(opt["currentValue"])
            elif opt.get("id") == "thought_level" and opt.get("currentValue"):
                extracted["effort"] = str(opt["currentValue"])
        return extracted

    async def _acp_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = 60,
    ) -> dict[str, Any]:
        if not self.process or self.process.returncode is not None:
            raise AppServerError("Antigravity ACP server is not running")
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            }
        )
        try:
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)

    async def _acp_notify(
        self, method: str, params: dict[str, Any] | None = None
    ) -> None:
        await self._send(
            {"jsonrpc": "2.0", "method": method, "params": params or {}}
        )

    async def _send(self, message: dict[str, Any]) -> None:
        if not self.process or not self.process.stdin or self.process.returncode is not None:
            raise AppServerError("Antigravity ACP server is not running")
        wire = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        async with self._write_lock:
            self.process.stdin.write(wire)
            await self.process.stdin.drain()

    async def _reader_loop(self) -> None:
        assert self.process and self.process.stdout
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning("Invalid JSON from agy acp: %r", line[:500])
                    continue
                if "id" in message and "method" in message:
                    asyncio.create_task(self._handle_server_request(message))
                elif "id" in message:
                    self._handle_response(message)
                elif "method" in message:
                    self._handle_acp_notification(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("Antigravity ACP reader failed")
        finally:
            self._fail_pending(AppServerError("Antigravity ACP connection closed"))
            if self.remote:
                self._emit("ssh/disconnected", {})

    async def _stderr_loop(self) -> None:
        assert self.process and self.process.stderr
        try:
            while line := await self.process.stderr.readline():
                LOG.info("agy-acp: %s", line.decode(errors="replace").rstrip())
        except asyncio.CancelledError:
            raise

    def _handle_response(self, message: dict[str, Any]) -> None:
        future = self._pending.get(message["id"])
        if not future or future.done():
            return
        if "error" in message:
            error = message["error"]
            future.set_exception(
                AppServerError(
                    f"{error.get('message', 'request failed')} (code={error.get('code')})"
                )
            )
        else:
            future.set_result(message.get("result") or {})

    async def _handle_server_request(self, message: dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message["id"]
        LOG.warning("Declined unexpected ACP server request: %s", method)
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"Client does not support server request: {method}",
                },
            }
        )

    def _handle_acp_notification(self, message: dict[str, Any]) -> None:
        if message.get("method") != "session/update":
            return
        params = message.get("params") or {}
        session_id = str(params.get("sessionId") or "")
        update = params.get("update") or {}
        if not session_id or not isinstance(update, dict):
            return
        kind = str(update.get("sessionUpdate") or "")
        if kind == "usage_update":
            used = update.get("used")
            size = update.get("size")
            if isinstance(used, int):
                self._emit(
                    "thread/tokenUsage/updated",
                    {
                        "threadId": session_id,
                        "tokenUsage": {
                            "last": {"totalTokens": used},
                            "modelContextWindow": size if isinstance(size, int) else None,
                        },
                    },
                )
        elif kind == "agent_message_chunk":
            self._thinking_sessions.discard(session_id)
            content = update.get("content") or {}
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                self._emit(
                    "item/agentMessage/delta",
                    {"threadId": session_id, "delta": content["text"]},
                )
        elif kind == "agent_thought_chunk":
            if session_id not in self._thinking_sessions:
                self._thinking_sessions.add(session_id)
                self._emit(
                    "item/started",
                    {"threadId": session_id, "item": {"type": "reasoning"}},
                )
        elif kind == "tool_call":
            self._thinking_sessions.discard(session_id)
            self._emit(
                "item/started",
                {"threadId": session_id, "item": _map_acp_tool_call(update)},
            )
        elif kind == "tool_call_update":
            if update.get("status") in {"completed", "failed"}:
                self._emit(
                    "item/completed",
                    {"threadId": session_id, "item": {"type": "mcpToolCall"}},
                )
        elif kind == "plan":
            entries = update.get("entries") or []
            if isinstance(entries, list):
                plan = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    status = str(entry.get("status") or "pending")
                    if status == "in_progress":
                        status = "inProgress"
                    plan.append(
                        {"step": entry.get("content") or "", "status": status}
                    )
                self._emit("turn/plan/updated", {"threadId": session_id, "plan": plan})

    def _emit(self, method: str, params: dict[str, Any]) -> None:
        for handler in self._handlers:
            try:
                result = handler(method, params)
                if inspect.isawaitable(result):
                    asyncio.create_task(result)
            except Exception:
                LOG.exception("Notification handler failed for %s", method)

    def _fail_pending(self, error: Exception) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)


def _map_acp_tool_call(update: dict[str, Any]) -> dict[str, Any]:
    tool_kind = str(update.get("kind") or "")
    name = str(update.get("name") or "")
    args = update.get("args") if isinstance(update.get("args"), dict) else {}
    if tool_kind == "execute" or name == "run_command":
        detail = args.get("toolSummary") or args.get("CommandLine") or update.get("title")
        return {"type": "commandExecution", "cwd": detail}
    if tool_kind == "edit" or name in {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
    }:
        return {"type": "fileChange", "changes": [1]}
    if name == "search_web":
        return {"type": "webSearch"}
    return {"type": "mcpToolCall", "tool": update.get("title") or name or "tool"}
