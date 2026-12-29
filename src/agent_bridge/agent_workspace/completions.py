"""个人 Web 工作台完成事件的进程内投递。"""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
from html.parser import HTMLParser
import re
from threading import Lock
from time import monotonic
import unicodedata
from uuid import uuid4

from agent_bridge.core.timeutil import utc_iso, utc_now

PREVIEW_LIMIT = 160


class _PreviewText(HTMLParser):
    _hidden = frozenset({"script", "style", "template", "head"})
    _breaks = frozenset({"br", "div", "p", "li", "tr", "td", "pre", "hr", "section"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._hidden:
            self.hidden.append(tag)
        elif tag in self._breaks and not self.hidden:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in self._breaks:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def reply_preview(blocks: tuple[str, ...]) -> str | None:
    parts = []
    for block in blocks:
        parser = _PreviewText()
        try:
            # 丢弃未闭合的标签尾部，避免原始标记进入通知。
            parser.feed(block + "\n")
        except (AssertionError, ValueError):
            continue
        parts.append("".join(parser.parts))
    normalized = " ".join("".join(
        ch for ch in " ".join(parts)
        if ch not in {"\ufffe", "\uffff"}
        and (ch.isspace() or ch in {"\u200c", "\u200d"} or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    ).split())
    if len(normalized) > PREVIEW_LIMIT:
        return normalized[:PREVIEW_LIMIT - 1].rstrip().rstrip("\u200c\u200d") + "…"
    return normalized or None


def identifier(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    return None


def record(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def visible_text(message: dict) -> tuple[str, ...]:
    content = message.get("content")
    if not isinstance(content, list):
        return ()
    return tuple(
        block["text"] for block in content
        if isinstance(block, dict) and block.get("type") == "text"
        and isinstance(block.get("text"), str) and block["text"].strip()
    )


@dataclass(frozen=True)
class Completion:
    session: str
    turn: str
    outcome: str
    reply: str | None = None
    preview: str | None = None


@dataclass(frozen=True)
class Receipt:
    id: str
    index: int
    actor: str
    agent: str
    target: str
    generation: str
    completion: Completion
    time: str
    expires: float

    def payload(self) -> dict:
        payload = {
            "id": self.id,
            "agent": self.agent,
            "session": self.completion.session,
            "turn": self.completion.turn,
            "outcome": self.completion.outcome,
            "reply": self.completion.reply,
            "completed_at": self.time,
        }
        if self.completion.outcome == "success" and self.completion.preview:
            payload["preview"] = self.completion.preview
        return payload


class CompletionInbox:
    def __init__(self, ttl: float = 900, capacity: int = 2048) -> None:
        self.epoch = uuid4().hex
        self._ttl = ttl
        self._capacity = capacity
        self._lock = Lock()
        self._index = 0
        self._receipts: OrderedDict[tuple[str, str, str, str], Receipt] = OrderedDict()

    def _prune(self, now: float) -> None:
        while self._receipts:
            key, receipt = next(iter(self._receipts.items()))
            if receipt.expires > now and len(self._receipts) <= self._capacity:
                break
            del self._receipts[key]

    def publish(self, actor: str, agent: str, target: str, generation: str, result: Completion) -> None:
        key = (actor, agent, result.session, result.turn)
        with self._lock:
            now = monotonic()
            self._prune(now)
            if key in self._receipts:
                return
            self._index += 1
            self._receipts[key] = Receipt(
                uuid4().hex, self._index, actor, agent, target, generation, result,
                utc_iso(utc_now()), now + self._ttl,
            )
            self._prune(now)

    def since(self, actor: str, cursor: str) -> tuple[str, list[Receipt]]:
        with self._lock:
            self._prune(monotonic())
            namespace = hashlib.sha256(f"{self.epoch}:{actor}".encode()).hexdigest()[:32]
            epoch, _, offset = cursor.partition(".")
            results = []
            if epoch == namespace and offset.isascii() and offset.isdecimal() and len(offset) <= 16:
                results = [
                    receipt for receipt in self._receipts.values()
                    if receipt.actor == actor and receipt.index > int(offset)
                ]
            return f"{namespace}.{self._index}", results

    def get(self, actor: str, receipt_id: str) -> Receipt | None:
        with self._lock:
            self._prune(monotonic())
            return next((
                receipt for receipt in self._receipts.values()
                if receipt.actor == actor and receipt.id == receipt_id
            ), None)
