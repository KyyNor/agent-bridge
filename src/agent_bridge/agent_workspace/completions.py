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

import regex
from markdown_it import MarkdownIt

from agent_bridge.core.timeutil import utc_iso, utc_now


class _PreviewMarkdown(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        # 连不允许打开的地址也要识别为链接，避免其目标退回可见的原始 Markdown。
        # 渲染结果仅供下方 HTMLParser 提取文本，不交给浏览器。
        return True


PREVIEW_LIMIT = 160
_MARKDOWN = _PreviewMarkdown("commonmark")
_MARKDOWN_TEXT = _PreviewMarkdown("commonmark", {"html": False})
_GRAPHEME = regex.compile(r"\X")
_LINK_TEXT = re.compile(r"(?:[a-z][a-z0-9+.-]*://|(?<![:/])//|www\.|mailto:|tel:)[^\s<>]+", re.IGNORECASE)
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)(?:display:none|visibility:(?:hidden|collapse)|content-visibility:hidden|opacity:0(?:\.0+)?)"
    r"(?:!important)?(?:;|$)"
)


@dataclass(slots=True)
class _PreviewElement:
    tag: str
    visible: bool
    summary_seen: bool = False


class _PreviewText(HTMLParser):
    # 没有浏览器布局状态，只提取能确认的正文结构。
    _text_tags = frozenset({
        "a", "abbr", "article", "b", "blockquote", "br", "caption", "cite", "code", "dd", "del", "details",
        "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i",
        "kbd", "li", "main", "mark", "ol", "p", "pre", "q", "s", "samp", "section", "small", "span",
        "strong", "sub", "summary", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "time", "tr", "u", "ul",
    })
    CDATA_CONTENT_ELEMENTS = (
        *HTMLParser.CDATA_CONTENT_ELEMENTS, "iframe", "noembed", "noframes", "noscript", "textarea", "title", "xmp",
    )
    _void = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
    _breaks = frozenset({
        "article", "blockquote", "br", "caption", "dd", "details", "div", "dt", "figcaption", "figure",
        "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "p", "pre", "section", "summary", "td", "th", "tr",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.elements: list[_PreviewElement] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(reversed(attrs))
        style = re.sub(r"/\*.*?\*/|\s+", "", attributes.get("style") or "", flags=re.DOTALL).lower()
        hidden = (
            "hidden" in attributes
            or (attributes.get("aria-hidden") or "").strip().lower() == "true"
            or {"hidden", "invisible", "sr-only"}.intersection((attributes.get("class") or "").split())
            or _HIDDEN_STYLE.search(style)
        )
        parent = self.elements[-1] if self.elements else None
        visible = tag in self._text_tags and not hidden and (parent is None or parent.visible)
        if parent is not None and parent.tag == "details":
            # 无论页面是否展开，都只取首个直接摘要。嵌套正文或后续摘要不可穿透。
            visible = visible and tag == "summary" and not parent.summary_seen
            if tag == "summary":
                parent.summary_seen = True
        if visible and tag in self._breaks:
            self.parts.append(" ")
        if tag not in self._void:
            self.elements.append(_PreviewElement(tag, visible))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # HTML 非 void 元素的自闭合斜线不会结束元素。
        self.handle_starttag(tag, attrs)
        if tag in self.CDATA_CONTENT_ELEMENTS:
            self.set_cdata_mode(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.elements) - 1, -1, -1):
            element = self.elements[index]
            if element.tag == "plaintext":
                return
            if element.tag == tag:
                del self.elements[index:]
                if element.visible and tag in self._breaks:
                    self.parts.append(" ")
                return
            # 畸形标签不能关闭一个被整体省略的未知子树外的祖先。
            if element.tag not in self._text_tags:
                return

    def handle_data(self, data: str) -> None:
        if not self.elements or (self.elements[-1].visible and self.elements[-1].tag != "details"):
            self.parts.append(data)


def reply_preview(blocks: tuple[str, ...]) -> str | None:
    parser = _PreviewText()
    try:
        # 一起解析各正文块，以便识别跨块的 Markdown 链接定义和隐藏子树。
        parser.feed(_MARKDOWN.render("\n\n".join(blocks).replace("\x00", "")))
        # HTML 块和代码可以含原样 Markdown。预览仍只收可读标签。
        text_parser = _PreviewText()
        text_parser.feed(_MARKDOWN_TEXT.render("".join(parser.parts)))
    except (AssertionError, ValueError):
        return None
    normalized = " ".join("".join(
        ch for ch in "".join(text_parser.parts)
        if ch not in {"\ufffe", "\uffff"}
        and (ch.isspace() or ch in {"\u200c", "\u200d"} or unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    ).split())
    normalized = " ".join(_LINK_TEXT.sub("", normalized).split())
    if len(normalized) > PREVIEW_LIMIT:
        end = 0
        for cluster in _GRAPHEME.finditer(normalized):
            if cluster.end() >= PREVIEW_LIMIT:
                break
            end = cluster.end()
        return normalized[:end].rstrip() + "…"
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
