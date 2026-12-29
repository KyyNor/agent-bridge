"""个人 Web 工作台完成事件的进程内投递。仅保留会话与结算引用。"""

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from agent_bridge.core.timeutil import utc_iso, utc_now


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
        return {
            "id": self.id,
            "agent": self.agent,
            "session": self.completion.session,
            "turn": self.completion.turn,
            "outcome": self.completion.outcome,
            "reply": self.completion.reply,
            "completed_at": self.time,
        }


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
