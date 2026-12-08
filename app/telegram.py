"""Minimal Telegram Bot API client for the simulator and real Telegram.

The API base URL and token are settings (TELEGRAM_API_BASE, TELEGRAM_BOT_TOKEN), so the same
code talks to http://127.0.0.1:8082/bot{token}/ or https://api.telegram.org/bot{token}/.
This module is used only by the intake poller and the dispatch worker. It is never exposed
as a model tool, and the token never appears in errors, logs or repr().

Send failures are split in two, because Telegram has no idempotency key for sendMessage:
- PreSendError: the request clearly did not reach Telegram (connection refused, DNS, connect
  timeout) or Telegram answered with an error. Safe to retry (if `retriable`).
- UncertainSendError: the request was sent but no complete answer came back (read timeout,
  connection reset). Telegram may have delivered the message: do not retry automatically.
"""
from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request


class TelegramError(RuntimeError):
    pass


class PreSendError(TelegramError):
    def __init__(self, msg: str, retriable: bool = True):
        super().__init__(msg)
        self.retriable = retriable


class UncertainSendError(TelegramError):
    pass


class TelegramClient:
    def __init__(self, api_base: str, token: str, timeout: float = 15.0):
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is not set")
        self._token = token
        self._base = api_base.replace("{token}", token)
        if not self._base.endswith("/"):
            self._base += "/"
        self.timeout = timeout

    @classmethod
    def from_settings(cls, s, timeout: float | None = None) -> "TelegramClient":
        return cls(s.telegram_api_base, s.telegram_bot_token, timeout or s.dispatch_send_timeout)

    def __repr__(self) -> str:  # never show the token
        return f"TelegramClient(base={self._clean(self._base)!r})"

    def _clean(self, text: str) -> str:
        return str(text).replace(self._token, "***") if self._token else str(text)

    def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        data = json.dumps(params or {}).encode()
        req = urllib.request.Request(self._base + method, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                body = r.read()
        except urllib.error.HTTPError as e:  # Telegram answered with an error: the message was not accepted
            try:
                desc = json.loads(e.read() or b"{}").get("description", "")
            except ValueError:
                desc = ""
            retriable = e.code == 429 or e.code >= 500
            raise PreSendError(self._clean(f"HTTP {e.code} {desc}".strip()), retriable=retriable) from None
        except urllib.error.URLError as e:  # failed while connecting or writing: nothing reached Telegram
            raise PreSendError(self._clean(f"not sent: {type(e.reason).__name__}: {e.reason}")) from None
        except (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException) as e:
            # request written, answer lost: Telegram may have accepted it
            raise UncertainSendError(self._clean(f"no answer after sending: {type(e).__name__}")) from None
        try:
            out = json.loads(body)
        except ValueError:
            raise UncertainSendError("unreadable answer after sending") from None
        if not out.get("ok"):
            raise PreSendError(self._clean(out.get("description", "ok=false")), retriable=False)
        return out["result"]

    # -- API methods used here -------------------------------------------------------
    def get_me(self) -> dict:
        return self.call("getMe")

    def delete_webhook(self) -> bool:
        return self.call("deleteWebhook", {"drop_pending_updates": False})

    def get_updates(self, offset: int | None, timeout: int = 25, limit: int = 50) -> list[dict]:
        params = {"timeout": timeout, "limit": limit, "allowed_updates": ["message", "edited_message"]}
        if offset is not None:
            params["offset"] = offset
        try:
            return self.call("getUpdates", params, timeout=timeout + 10)
        except UncertainSendError as e:  # reading updates is harmless to repeat
            raise PreSendError(str(e)) from None

    def send_message(self, chat_id: str | int, text: str) -> dict:
        return self.call("sendMessage", {"chat_id": int(chat_id), "text": text})
