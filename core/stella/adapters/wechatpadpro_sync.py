from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import ssl
import struct
import urllib.error
import urllib.parse
import urllib.request

from stella.net import urlopen  # K52: never through a port proxy
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..capabilities import CapabilityStatus


class WeChatPadProSyncError(RuntimeError):
    pass


class _WebSocket:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, max_frame_bytes: int = 16 * 1024 * 1024) -> None:
        self.reader = reader
        self.writer = writer
        self.max_frame_bytes = max_frame_bytes
        self.closed = False
        self.fragments: list[bytes] = []
        self.write_lock = asyncio.Lock()

    async def recv(self) -> str | bytes | None:
        while not self.closed:
            first, second = await self.reader.readexactly(2)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", await self.reader.readexactly(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", await self.reader.readexactly(8))[0]
            if size > self.max_frame_bytes:
                raise WeChatPadProSyncError("websocket_frame_too_large")
            mask = await self.reader.readexactly(4) if masked else b""
            payload = await self.reader.readexactly(size)
            if mask:
                payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            if opcode == 0x8:
                await self.close()
                return None
            if opcode == 0x9:
                await self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in {0x1, 0x2}:
                self.fragments = [payload]
                if first & 0x80:
                    return self._decode(payload, opcode)
                continue
            if opcode != 0x0 or not self.fragments:
                continue
            self.fragments.append(payload)
            if first & 0x80:
                combined = b"".join(self.fragments)
                self.fragments = []
                return self._decode(combined, 0x1)
        return None

    @staticmethod
    def _decode(payload: bytes, opcode: int) -> str | bytes:
        if opcode == 0x2:
            return payload
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WeChatPadProSyncError("websocket_text_not_utf8") from exc

    async def send_text(self, value: str) -> None:
        if self.closed:
            raise ConnectionError("websocket_closed")
        await self._send_frame(0x1, value.encode("utf-8"))

    async def _send_frame(self, opcode: int, payload: bytes = b"") -> None:
        async with self.write_lock:
            mask = secrets.token_bytes(4)
            masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
            size = len(masked)
            if size < 126:
                header = bytes((0x80 | opcode, 0x80 | size))
            elif size < 65_536:
                header = bytes((0x80 | opcode, 0x80 | 126)) + struct.pack("!H", size)
            else:
                header = bytes((0x80 | opcode, 0x80 | 127)) + struct.pack("!Q", size)
            self.writer.write(header + mask + masked)
            await self.writer.drain()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            await self._send_frame(0x8)
        except (ConnectionError, OSError):
            pass
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except (ConnectionError, OSError):
            pass


class WeChatPadProSyncListener:
    """Independent persistent listener for the verified Business sync socket."""

    def __init__(self, *, api_base_url: str, sync_base_url: str, authcode: str, timeout_seconds: float = 30.0, heartbeat_seconds: float = 25.0, reconnect_max_seconds: float = 60.0) -> None:
        for name, value in (("api_base_url", api_base_url), ("sync_base_url", sync_base_url)):
            parts = urlsplit(value.strip())
            if parts.scheme not in {"http", "https"} or not parts.netloc or parts.query or parts.fragment:
                raise ValueError(f"{name} must be an absolute http(s) URL")
        if not authcode.strip():
            raise ValueError("authcode must be non-empty")
        self.api_base_url = api_base_url.rstrip("/")
        self.sync_base_url = sync_base_url.rstrip("/")
        self.authcode = authcode.strip()
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.heartbeat_seconds = max(5.0, float(heartbeat_seconds))
        self.reconnect_max_seconds = max(1.0, float(reconnect_max_seconds))
        self.logger = logging.getLogger("stella.wechatpadpro.sync")
        self._connection: _WebSocket | None = None

    def capability_status(self) -> dict[str, CapabilityStatus]:
        return {
            "receive": CapabilityStatus("receive", "ready", details={"transport": "websocket", "connected": self._connection is not None}),
            "reconnect": CapabilityStatus("reconnect", "ready", details={"strategy": "exponential_backoff", "max_seconds": self.reconnect_max_seconds}),
            "stop": CapabilityStatus("stop", "ready", details={"graceful_close": True}),
        }

    async def run_forever(self, on_event: Callable[[Mapping[str, Any]], Any | Awaitable[Any]], *, stop_event: asyncio.Event) -> None:
        if not callable(on_event):
            raise TypeError("on_event must be callable")
        delay = 1.0
        seen: set[str] = set()
        while not stop_event.is_set():
            try:
                connection = await self._connect()
                self._connection = connection
                delay = 1.0
                parts = urlsplit(self.sync_base_url)
                self.logger.info(
                    "wechatpadpro_sync_connected sync_host=%s sync_port=%s",
                    parts.hostname,
                    parts.port or (443 if parts.scheme == "https" else 80),
                )
                while not stop_event.is_set():
                    try:
                        frame = await asyncio.wait_for(connection.recv(), timeout=self.heartbeat_seconds)
                    except asyncio.TimeoutError:
                        await connection.send_text("ping")
                        self.logger.debug("wechatpadpro_sync_heartbeat_sent")
                        continue
                    if frame is None:
                        raise ConnectionError("sync_stream_ended")
                    try:
                        payload = json.loads(frame.decode("utf-8") if isinstance(frame, bytes) else frame)
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self.logger.debug("wechatpadpro_sync_non_json_frame")
                        continue
                    if not isinstance(payload, Mapping):
                        continue
                    data = payload.get("Data")
                    envelope = data.get("data") if isinstance(data, Mapping) else None
                    messages = envelope.get("messages") if isinstance(envelope, Mapping) else None
                    if not isinstance(messages, list):
                        self.logger.debug("wechatpadpro_sync_non_message_frame")
                        continue
                    for event in messages:
                        if not isinstance(event, Mapping):
                            continue
                        message_id = str(event.get("new_msg_id") or event.get("MsgId") or event.get("msg_id") or "")
                        if message_id and message_id in seen:
                            continue
                        if message_id:
                            seen.add(message_id)
                            if len(seen) > 10_000:
                                seen = set(tuple(seen)[-5_000:])
                        result = on_event(event)
                        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                            await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                parts = urlsplit(self.sync_base_url)
                error_type = type(exc).__name__
                self.logger.warning(
                    "wechatpadpro_sync_disconnected error_type=%s sync_host=%s sync_port=%s retry_seconds=%s",
                    error_type,
                    parts.hostname,
                    parts.port or (443 if parts.scheme == "https" else 80),
                    delay,
                    extra={"error_type": error_type, "retry_seconds": delay},
                )
            finally:
                connection, self._connection = self._connection, None
                if connection is not None:
                    await connection.close()
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(self.reconnect_max_seconds, delay * 2)
        self.logger.info("wechatpadpro_sync_stopped")

    async def stop(self) -> None:
        if self._connection is not None:
            await self._connection.close()

    async def _connect(self) -> _WebSocket:
        ticket_payload = await asyncio.to_thread(self._request_ticket)
        data = ticket_payload.get("Data")
        if not isinstance(data, Mapping):
            raise WeChatPadProSyncError("websocket_ticket_data_missing")
        ticket = str(data.get("ticket") or "").strip()
        path = str(data.get("websocket_path") or "/ws/sync").strip()
        if not ticket:
            raise WeChatPadProSyncError("websocket_ticket_missing")
        ws_url = _ticket_url(self.sync_base_url, path, ticket)
        return await _connect_websocket(ws_url, timeout_seconds=self.timeout_seconds)

    def _request_ticket(self) -> Mapping[str, Any]:
        url = f"{self.api_base_url}/api/Runtime/WebSocketTicket?{urllib.parse.urlencode({'authcode': self.authcode})}"
        request = urllib.request.Request(
            url,
            method="POST",
            headers={"Accept": "application/json", "X-Access-Token": self.authcode, "User-Agent": "Stella-WeChatPadPro/1.0"},
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise WeChatPadProSyncError("websocket_ticket_request_failed") from exc
        if not isinstance(payload, Mapping) or (str(payload.get("Code")) not in {"0", "200"} and payload.get("Success") is not True):
            raise WeChatPadProSyncError("websocket_ticket_rejected")
        return payload


def _ticket_url(sync_base_url: str, provider_path: str, ticket: str) -> str:
    if provider_path.startswith(("ws://", "wss://")):
        parts = urlsplit(provider_path)
        scheme, netloc, path, query = parts.scheme, parts.netloc, parts.path, parts.query
    else:
        base = urlsplit(sync_base_url)
        scheme = "wss" if base.scheme == "https" else "ws"
        netloc = base.netloc
        provider = urlsplit(provider_path)
        path = provider.path or "/ws/sync"
        query = provider.query
    parameters = [(key, value) for key, value in parse_qsl(query, keep_blank_values=True) if key.casefold() != "ticket"]
    parameters.append(("ticket", ticket))
    return urlunsplit((scheme, netloc, path, urlencode(parameters), ""))


async def _connect_websocket(url: str, *, timeout_seconds: float) -> _WebSocket:
    parts = urlsplit(url)
    if parts.scheme not in {"ws", "wss"} or not parts.hostname:
        raise ValueError("sync websocket URL must use ws or wss")
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    context = ssl.create_default_context() if parts.scheme == "wss" else None
    reader, writer = await asyncio.wait_for(asyncio.open_connection(parts.hostname, port, ssl=context), timeout=timeout_seconds)
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    request_path = parts.path or "/"
    if parts.query:
        request_path += "?" + parts.query
    host_header = parts.hostname if parts.port is None else f"{parts.hostname}:{port}"
    handshake = (
        f"GET {request_path} HTTP/1.1\r\nHost: {host_header}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(handshake.encode("ascii"))
    try:
        await asyncio.wait_for(writer.drain(), timeout=timeout_seconds)
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout_seconds)
        lines = response.decode("latin1", errors="replace").splitlines()
        headers = {name.strip().casefold(): value.strip() for line in lines[1:] if ":" in line for name, value in [line.split(":", 1)]}
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        if not lines or " 101 " not in lines[0] or headers.get("sec-websocket-accept") != expected:
            raise ConnectionError("websocket_handshake_rejected")
    except BaseException:
        writer.close()
        await writer.wait_closed()
        raise
    return _WebSocket(reader, writer)


__all__ = ["WeChatPadProSyncError", "WeChatPadProSyncListener"]
