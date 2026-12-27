from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import re
import time
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Iterator
from xml.etree import ElementTree

from aiohttp import ClientError, ClientSession
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

CALLBACK_PATH = "/wecom/callback"
API_ROOT = "https://qyapi.weixin.qq.com/cgi-bin"


@dataclass(frozen=True, slots=True)
class WeComCallbackConfig:
    corp_id: str
    token: str = field(repr=False)
    aes_key: bytes = field(repr=False)
    bind_host: str
    bind_port: int

    @classmethod
    def from_env(cls) -> WeComCallbackConfig:
        corp_id = _required("WECOM_CORP_ID")
        token = _required("WECOM_CALLBACK_TOKEN")
        encoded_key = _required("WECOM_ENCODING_AES_KEY")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", corp_id):
            raise ValueError("Invalid WECOM_CORP_ID")
        if not re.fullmatch(r"[A-Za-z0-9]{1,32}", token):
            raise ValueError("Invalid WECOM_CALLBACK_TOKEN")
        if not re.fullmatch(r"[A-Za-z0-9+/]{43}", encoded_key):
            raise ValueError("Invalid WECOM_ENCODING_AES_KEY")
        bind_host = os.getenv("WECOM_BIND_HOST", "127.0.0.1").strip()
        try:
            address = ip_address(bind_host)
            if address.is_unspecified or address.is_global or address.is_multicast:
                raise ValueError
        except ValueError:
            raise ValueError("WECOM_BIND_HOST must be a loopback or private IP") from None
        try:
            bind_port = int(os.getenv("WECOM_BIND_PORT", "8766"))
            if not 1 <= bind_port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("Invalid WECOM_BIND_PORT") from None
        return cls(corp_id, token, base64.b64decode(encoded_key + "=", validate=True), bind_host, bind_port)


@dataclass(frozen=True, slots=True)
class WeComConfig:
    callback: WeComCallbackConfig
    agent_id: int
    secret: str = field(repr=False)
    allowed_users: frozenset[str]

    @classmethod
    def from_env(cls) -> WeComConfig:
        callback = WeComCallbackConfig.from_env()
        agent_id = _required("WECOM_AGENT_ID")
        secret = _required("WECOM_APP_SECRET")
        allowed_users = frozenset(
            item.strip().lower()
            for item in _required("WECOM_ALLOWED_USER_IDS").split(",")
            if item.strip()
        )
        if not re.fullmatch(r"[0-9]{1,16}", agent_id) or int(agent_id) == 0:
            raise ValueError("Invalid WECOM_AGENT_ID")
        if not allowed_users or any(not valid_user_id(user) for user in allowed_users):
            raise ValueError("WECOM_ALLOWED_USER_IDS must contain valid member UserIDs")
        return cls(callback, int(agent_id), secret, allowed_users)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def valid_user_id(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", value) is not None


def parse_xml(data: bytes) -> ElementTree.Element:
    try:
        text = data.decode("utf-8")
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError("XML declarations are forbidden")
        root = ElementTree.fromstring(text)
    except (UnicodeError, ElementTree.ParseError) as exc:
        raise ValueError("Invalid XML") from exc
    if root.tag != "xml":
        raise ValueError("Invalid XML root")
    return root


def decrypt_callback(
    config: WeComCallbackConfig, encrypted: str, signature: str, timestamp: str, nonce: str,
) -> bytes:
    if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(time.time() - int(timestamp)) > 300:
        raise ValueError("Invalid callback timestamp")
    if not re.fullmatch(r"[A-Fa-f0-9]{40}", signature) or not 1 <= len(nonce) <= 128:
        raise ValueError("Invalid callback signature parameters")
    signed = "".join(sorted((config.token, timestamp, nonce, encrypted)))
    expected = hashlib.sha1(signed.encode()).hexdigest()
    if not hmac.compare_digest(expected, signature.lower()):
        raise ValueError("Invalid callback signature")

    try:
        ciphertext = base64.b64decode(encrypted, validate=True)
    except ValueError as exc:
        raise ValueError("Invalid callback encoding") from exc
    if not ciphertext or len(ciphertext) % 32:
        raise ValueError("Invalid callback ciphertext length")
    decryptor = Cipher(algorithms.AES(config.aes_key), modes.CBC(config.aes_key[:16])).decryptor()
    unpadder = padding.PKCS7(256).unpadder()
    data = unpadder.update(decryptor.update(ciphertext) + decryptor.finalize()) + unpadder.finalize()
    if len(data) < 20:
        raise ValueError("Invalid callback payload")
    end = 20 + int.from_bytes(data[16:20], "big")
    if end > len(data) or not hmac.compare_digest(data[end:], config.corp_id.encode()):
        raise ValueError("Invalid callback recipient")
    return data[20:end]


def split_utf8(text: str, limit: int = 2048) -> Iterator[str]:
    data = text.encode()
    start = 0
    while start < len(data):
        end = min(start + limit, len(data))
        if end < len(data):
            while end > start and data[end] & 0xC0 == 0x80:
                end -= 1
            if end == start:
                raise ValueError("Message limit is smaller than a UTF-8 character")
            midpoint = start + (end - start) // 2
            paragraph = data.rfind(b"\n\n", midpoint, end)
            newline = data.rfind(b"\n", midpoint, end)
            if paragraph >= midpoint:
                end = paragraph + 2
            elif newline >= midpoint:
                end = newline + 1
        yield data[start:end].decode()
        start = end


class WeComError(RuntimeError):
    pass


class WeComAPI:
    def __init__(self, config: WeComConfig, session: ClientSession):
        self.config = config
        self.session = session
        self._token = ""
        self._expires_at = 0.0
        self._token_lock = asyncio.Lock()

    async def _request(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        try:
            async with self.session.request(
                method, f"{API_ROOT}/{endpoint}", allow_redirects=False, **kwargs,
            ) as response:
                result = await response.json()
                if response.status != 200 or not isinstance(result, dict):
                    raise WeComError(f"WeCom {endpoint} returned HTTP {response.status}")
        except (ClientError, TimeoutError, ValueError) as exc:
            # aiohttp exceptions can contain the request URL and its credentials.
            raise WeComError(f"WeCom {endpoint} failed ({type(exc).__name__})") from None
        return result

    async def _access_token(self, invalid_token: str | None = None) -> str:
        async with self._token_lock:
            if invalid_token == self._token:
                self._expires_at = 0
            if time.monotonic() < self._expires_at:
                return self._token
            result = await self._request("GET", "gettoken", params={
                "corpid": self.config.callback.corp_id, "corpsecret": self.config.secret,
            })
            code = result.get("errcode")
            token = result.get("access_token")
            lifetime = result.get("expires_in")
            if code != 0 or not isinstance(token, str) or not token or not isinstance(lifetime, int):
                raise WeComError(f"WeCom gettoken rejected the request ({code})")
            self._token = token
            self._expires_at = time.monotonic() + max(0, lifetime - 60)
            return token

    async def send_text(self, user_id: str, text: str) -> None:
        for part in split_utf8(text):
            await self._send("message/send", {
                "touser": user_id, "msgtype": "text", "text": {"content": part}, "safe": 1,
            })

    async def send_card(self, user_id: str, card: dict[str, Any]) -> str | None:
        result = await self._send("message/send", {
            "touser": user_id, "msgtype": "template_card", "template_card": card,
        })
        code = result.get("response_code")
        return code if isinstance(code, str) and code else None

    async def finish_card(self, user_id: str, response_code: str, label: str) -> None:
        await self._send("message/update_template_card", {
            "userids": [user_id], "response_code": response_code,
            "button": {"replace_name": label},
        })

    async def _send(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        payload = {**payload, "agentid": self.config.agent_id}
        token = await self._access_token()
        result = await self._request("POST", endpoint, params={"access_token": token}, json=payload)
        if result.get("errcode") in (40014, 42001):
            token = await self._access_token(invalid_token=token)
            result = await self._request("POST", endpoint, params={"access_token": token}, json=payload)
        code = result.get("errcode")
        if code == 60020:
            raise WeComError(f"WeCom {endpoint} rejected the server's egress IP (60020)")
        if code == 81013 or result.get("invaliduser") or result.get("unlicenseduser"):
            raise WeComError(f"WeCom {endpoint} rejected the recipient ({code}); check app visibility")
        if code != 0:
            raise WeComError(f"WeCom {endpoint} failed ({code})")
        return result
