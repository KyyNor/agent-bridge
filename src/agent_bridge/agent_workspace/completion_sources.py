"""从已经授权的工作台传输识别轮次结算。"""

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import re

import httpx

from .completions import Completion, identifier, record, reply_preview, visible_text


logger = logging.getLogger(__name__)
Publish = Callable[[Completion], None]
DSH_OUTCOMES = {
    "completed": "success",
    "aborted": "cancelled",
    "error": "failure",
    "max-tokens": "failure",
    "blocked": "failure",
}


def decode(raw: str | bytes) -> dict:
    try:
        return record(json.loads(raw))
    except (ValueError, RecursionError):
        return {}


@dataclass
class DshTurn:
    number: int
    reply: str | None = None
    preview: str | None = None


@dataclass
class DshFollow:
    session: str
    cursor: int = -1
    current: DshTurn | None = None
    opened: bool = False

    def event(self, event: dict) -> Completion | None:
        seq = event.get("seq")
        if type(seq) is not int or seq <= self.cursor:
            return None
        self.cursor = seq
        data = record(event.get("data"))
        turn = data.get("turn")
        if type(turn) is not int or turn < 0:
            return None
        kind = event.get("type")
        if kind == "turn/start":
            self.current = DshTurn(turn)
        current = self.current
        if current is None or current.number != turn:
            return None
        if kind == "assistant/message":
            message = record(data.get("message"))
            if message.get("role") == "assistant" and data.get("interrupted") is not True:
                current.reply = str(seq)
                current.preview = reply_preview(visible_text(message))
        if kind != "turn/end":
            return None
        self.current = None
        reason = record(data.get("reason")).get("kind")
        outcome = DSH_OUTCOMES.get(reason) if isinstance(reason, str) else None
        if not outcome or (outcome == "success" and current.reply is None):
            return None
        if outcome == "success":
            return Completion(self.session, str(turn), outcome, current.reply, current.preview)
        return Completion(self.session, str(turn), outcome)


class DshCompletionSource:
    def __init__(self, publish: Publish) -> None:
        self._publish = publish
        self._streams: dict[str, DshFollow] = {}

    def client_frame(self, raw: str | bytes) -> None:
        frame = decode(raw)
        stream_id = identifier(frame.get("streamId"))
        if stream_id is None:
            return
        if frame.get("type") == "cancel":
            self._streams.pop(stream_id, None)
        if frame.get("type") != "open" or frame.get("endpoint") != "session/follow":
            return
        args = record(record(frame.get("payload")).get("args"))
        address = record(record(args.get("request")).get("address"))
        session = identifier(address.get("sessionId"))
        if address.get("kind") == "session" and session and len(self._streams) < 64:
            self._streams[stream_id] = DshFollow(session)

    def server_frame(self, raw: str | bytes) -> None:
        if not self._streams:
            return
        frame = decode(raw)
        stream_id = identifier(frame.get("streamId"))
        if stream_id is None:
            return
        follow = self._streams.get(stream_id)
        if follow is None:
            return
        if frame.get("type") in ("error", "end"):
            del self._streams[stream_id]
        if frame.get("type") != "item":
            return
        item = record(frame.get("value"))
        if item.get("type") == "snapshot":
            header = record(item.get("header"))
            if header.get("id") != follow.session or header.get("origin") == "subagent":
                del self._streams[stream_id]
                return
            # 回填仍在运行的一轮。打开历史会话时不重放已完成的轮次。
            rows = item.get("records")
            if isinstance(rows, list):
                for row in rows:
                    follow.event(record(record(row).get("event")))
            cursor = item.get("cursor")
            if type(cursor) is int:
                follow.cursor = max(follow.cursor, cursor)
            follow.opened = True
        if item.get("type") == "event" and follow.opened:
            result = follow.event(record(item.get("event")))
            if result:
                self._publish(result)


class PiCompletionSource:
    def __init__(self, session: str, target: str, cookie: str, publish: Publish) -> None:
        self._session = session
        self._target = target
        self._cookie = cookie
        self._publish = publish
        self._buffer = b""
        self._discard_frame = False
        self._connected = False
        self._running = False
        self._user_timestamp: int | None = None
        self._turn: str | None = None
        self._assistant: tuple[int, str] | None = None

    async def feed(self, chunk: bytes) -> None:
        # 该版本 Pi Web 每条 SSE 事件为单行 JSON 加两个 LF，保留跨网络分块的尾部。
        frames = (self._buffer + chunk).split(b"\n\n")
        for frame in frames[:-1]:
            if not self._discard_frame and len(frame) <= 2_000_000 and frame.startswith(b"data:"):
                await self.event(decode(frame[5:]))
            self._discard_frame = False
        self._buffer = frames[-1]
        if len(self._buffer) > 2_000_000:
            self._buffer = self._buffer[-1:]
            self._discard_frame = True

    async def event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "connected":
            self._connected = event.get("sessionId") == self._session
        if not self._connected:
            return
        if kind == "agent_start":
            self._running = True
            self._user_timestamp = None
            self._turn = None
            self._assistant = None
        if not self._running:
            return
        if kind == "message_end":
            message = record(event.get("message"))
            timestamp = message.get("timestamp")
            if type(timestamp) is int and message.get("role") == "user":
                self._assistant = None
                self._user_timestamp = timestamp
                self._turn = None
            if type(timestamp) is int and message.get("role") == "assistant":
                reason = message.get("stopReason")
                self._assistant = (timestamp, reason) if isinstance(reason, str) else None
        if (kind == "user_message_entry" and self._user_timestamp is not None
                and event.get("timestamp") == self._user_timestamp):
            self._turn = identifier(event.get("entryId"))
        if kind == "agent_settled" and event.get("subagentsActive") is not True:
            self._running = False
            if self._turn:
                await self._settle(self._turn, event.get("aborted") is True)

    async def _settle(self, turn: str, aborted: bool) -> None:
        try:
            async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
                response = await client.get(
                    f"{self._target}/api/sessions/{self._session}?tree=summary&deferThinking&deferMedia",
                    headers={"cookie": self._cookie},
                )
                response.raise_for_status()
                history = record(response.json())
        except (httpx.HTTPError, ValueError, RecursionError) as exc:
            logger.warning("Pi 工作台结算历史核验失败 reason=%s", type(exc).__name__)
            return
        if history.get("sessionId") != self._session:
            return
        result = self._match_history(history, turn, aborted)
        if result:
            self._publish(result)

    def _match_history(self, history: dict, turn: str, aborted: bool) -> Completion | None:
        if record(record(history.get("info")).get("relation")).get("kind") == "subagent":
            return None
        context = record(history.get("context"))
        ids, messages = context.get("entryIds"), context.get("messages")
        if not isinstance(ids, list) or not isinstance(messages, list) or len(ids) != len(messages):
            return None
        if ids.count(turn) != 1:
            return None
        index = ids.index(turn)
        user = record(messages[index])
        if user.get("role") != "user" or user.get("timestamp") != self._user_timestamp:
            return None
        if aborted:
            return Completion(self._session, turn, "cancelled")
        if not self._assistant:
            return None
        timestamp, reason = self._assistant
        matches = []
        for entry_id, raw_message in zip(ids[index + 1:], messages[index + 1:]):
            message = record(raw_message)
            if message.get("role") == "user":
                break
            if message.get("role") == "assistant" and message.get("timestamp") == timestamp:
                matches.append((entry_id, message))
        if len(matches) != 1:
            return None
        entry_id, message = matches[0]
        if message.get("stopReason") != reason:
            return None
        if reason in ("error", "length"):
            return Completion(self._session, turn, "failure")
        if reason == "aborted":
            return Completion(self._session, turn, "cancelled")
        reply = identifier(entry_id)
        if reason == "stop" and reply:
            return Completion(self._session, turn, "success", reply, reply_preview(visible_text(message)))
        return None


HTTP_SOURCES = {
    "pi": (re.compile(r"/api/agent/([A-Za-z0-9_-]{1,128})/events"), PiCompletionSource),
}
WEBSOCKET_SOURCES = {("dsh", "/api/remote.mux"): DshCompletionSource}
