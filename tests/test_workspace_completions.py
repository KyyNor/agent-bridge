import json

from fastapi import FastAPI, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from agent_bridge.access_control.identity import ActorIdentity
from agent_bridge.agent_workspace.completion_sources import DshCompletionSource, PiCompletionSource
from agent_bridge.agent_workspace.completions import Completion, CompletionInbox, PREVIEW_LIMIT, reply_preview
from agent_bridge.api.routes.workspace_completion import create_completion_routes
from agent_bridge.core.domain import AccessDenied, AgentBridgeError


def test_dsh_only_pairs_live_turn_with_visible_content_of_same_session():
    results = []
    source = DshCompletionSource(results.append)

    def follow(stream, session):
        source.client_frame(json.dumps({
            "type": "open", "endpoint": "session/follow", "streamId": stream,
            "payload": {"args": {"request": {"address": {"kind": "session", "sessionId": session}}}},
        }))
        send(stream, {"type": "snapshot", "header": {"id": session}, "records": [], "cursor": 0})

    def send(stream, value):
        source.server_frame(json.dumps({"type": "item", "streamId": stream, "value": value}))

    def event(stream, seq, kind, turn, **data):
        send(stream, {"type": "event", "event": {"seq": seq, "type": kind, "data": {"turn": turn, **data}}})

    follow("stream-one", "session-one")
    follow("stream-two", "session-two")
    text = {"role": "assistant", "content": [
        {"type": "thinking", "text": "内部思考"},
        {"type": "toolResult", "text": "工具输出"},
        {"type": "text", "text": "正文"},
    ], "usage": {"detail": "内部元数据"}}
    event("stream-one", 1, "turn/start", 1)
    event("stream-two", 1, "turn/start", 1)
    event("stream-one", 2, "assistant/message", 1, message=text)
    event("stream-two", 2, "turn/end", 1, reason={"kind": "completed"})
    event("stream-one", 3, "assistant/message", 1, message=text)
    event("stream-one", 4, "assistant/attempt", 1, message=text)
    event("stream-one", 5, "turn/end", 1, reason={"kind": "completed"})
    event("stream-one", 5, "turn/end", 1, reason={"kind": "completed"})
    event("stream-one", 6, "turn/start", 2)
    event("stream-one", 7, "assistant/message", 2, message=text, interrupted=True)
    event("stream-one", 8, "turn/end", 2, reason={"kind": "aborted", "reason": "诊断"})
    event("stream-one", 9, "turn/start", 3)
    event("stream-one", 10, "turn/end", 3, reason={"kind": "error", "error": {"message": "诊断"}})
    event("stream-one", 11, "turn/start", 4)
    event("stream-one", 12, "assistant/message", 4, message={
        "role": "assistant", "content": [{"type": "text", "text": "<style>隐藏内容</style>"}],
    })
    event("stream-one", 13, "turn/end", 4, reason={"kind": "completed"})
    assert results == [
        Completion("session-one", "1", "success", "3", "正文"),
        Completion("session-one", "2", "cancelled"),
        Completion("session-one", "3", "failure"),
        Completion("session-one", "4", "success", "12"),
    ]


@pytest.mark.asyncio
async def test_pi_requires_settled_and_matches_the_committed_branch(monkeypatch):
    results = []
    source = PiCompletionSource("session", "http://127.0.0.1:1234", "pi_web_session=fixture", results.append)
    history = {"context": {"entryIds": [], "messages": []}}

    async def settle(turn, aborted):
        result = source._match_history(history, turn, aborted)
        if result:
            results.append(result)

    monkeypatch.setattr(source, "_settle", settle)
    await source.event({"type": "connected", "sessionId": "session"})
    for turn in (1, 2):
        user = {"role": "user", "timestamp": turn * 2}
        assistant = {"role": "assistant", "timestamp": turn * 2 + 1,
                     "stopReason": "stop", "content": [{"type": "text", "text": "正文"}]}
        await source.event({"type": "agent_start"})
        await source.event({"type": "message_end", "message": user})
        await source.event({"type": "user_message_entry", "timestamp": user["timestamp"], "entryId": f"user-{turn}"})
        await source.event({"type": "message_end", "message": assistant})
        history["context"]["entryIds"].extend((f"user-{turn}", f"reply-{turn}"))
        history["context"]["messages"].extend((user, assistant))
        await source.event({"type": "agent_end"})
        await source.event({"type": "prompt_done"})
        assert len(results) == turn - 1
        await source.event({"type": "agent_settled", "subagentsActive": True})
        assert len(results) == turn - 1
        event = b'data: {"type":"agent_settled"}\n\n'
        await source.feed(event[:18])
        await source.feed(event[18:])
        await source.event({"type": "agent_settled"})
    assert results == [
        Completion("session", "user-1", "success", "reply-1", "正文"),
        Completion("session", "user-2", "success", "reply-2", "正文"),
    ]


def test_preview_strips_html_and_limits_unicode_text():
    assert reply_preview((
        '<div> 一 &amp; 二 <script>内部脚本</script></div><style>内部样式</style>',
        '三\u202e\x00 <img src="tool-output">四',
    )) == "一 & 二 三 四"
    assert reply_preview(("<script>仅原始 HTML</script>",)) is None
    assert reply_preview(("🙂" * PREVIEW_LIMIT,)) == "🙂" * PREVIEW_LIMIT
    assert reply_preview(("🙂" * (PREVIEW_LIMIT + 1),)) == "🙂" * (PREVIEW_LIMIT - 1) + "…"


@pytest.mark.parametrize("cluster", ["e\u0301", "🇨🇳", "👍🏽", "👩‍💻"])
def test_preview_truncates_without_splitting_graphemes(cluster):
    prefix = "字" * (PREVIEW_LIMIT - len(cluster))
    assert reply_preview((prefix + cluster,)) == prefix + cluster
    assert reply_preview((prefix + cluster + "尾",)) == prefix + "…"
    prefix = prefix[:-1]
    assert reply_preview((prefix + cluster + "末尾",)) == prefix + cluster + "…"


def test_preview_excludes_hidden_content_and_markdown_destinations():
    assert reply_preview((
        '正文 <span HIDDEN="until-found"><span>secret-hidden</span></span>'
        '<i aria-hidden="true">secret-aria</i>'
        '<span style="display: /* comment */ none !important">secret-css</span>'
        '<i class="invisible">secret-class</i>'
        '<a href="/download?token=secret-html">HTML 标签</a>',
        '[查看](/download?token=secret-inline "(附带标题)") '
        '[文档][ref] ![图像](/download?token=secret-image) '
        '<https://example.org?token=secret-autolink> https://example.org?token=secret-bare',
        '[ref]: /download?token=secret-reference',
        '[受限](javascript:secret-scheme)',
        '<div>[内部链接](/download?token=secret-raw-block)</div>',
    )) == "正文 HTML 标签 查看 文档 受限 内部链接"


def test_preview_keeps_only_first_direct_details_summary_and_adjacent_text():
    assert reply_preview((
        "开头<details>折叠正文<summary><b>首个摘要</b><dialog>摘要内弹窗</dialog></summary>"
        "<div><details open><summary>嵌套摘要</summary>嵌套正文</details></div>"
        "<summary>第二摘要</summary></details>紧邻正文"
        "<details open><summary>另一摘要</summary>依赖页面状态的正文</details>结尾",
    )) == "开头 首个摘要 紧邻正文 另一摘要 结尾"
    assert reply_preview(("<details><summary hidden>隐藏摘要</summary><summary>后续摘要</summary></details>",)) is None


def test_preview_excludes_dialog_and_unknown_html_subtrees():
    assert reply_preview((
        "前文 <dialog><p>未打开弹窗</p><details><summary>弹窗内摘要</summary></details></dialog>"
        "<dialog open>仍依赖页面状态的弹窗</dialog><custom-panel><span>组件正文</span></custom-panel>"
        "<details><textarea/></details>伪造结束标签</textarea>折叠正文<summary>保留摘要</summary></details>"
        " <p>相邻正文</p>",
    )) == "前文 保留摘要 相邻正文"
    assert reply_preview(("<dialog>仅隐藏正文</dialog>",)) is None
    assert reply_preview(("前文 <div><custom-panel></div>未知组件仍然隐藏</custom-panel></div>结尾",)) == "前文 结尾"
    assert reply_preview(("前文 <details><plaintext></plaintext></details>仍是折叠正文",)) == "前文"


def test_feed_binds_reader_cursor_destination_and_runtime_generation():
    inbox = CompletionInbox()

    class Identity:
        def resolve_base(self, request):
            return ActorIdentity(request.headers.get("fixture-actor", "owner"), "", "web_sso")

        resolve = resolve_base

    class Service:
        generation = "generation"
        allowed = True

        def workspace_runtime(self, agent):
            assert agent == "dsh"
            return self

        def authorize_personal_runtime_target(self, actor, target):
            assert actor == "owner" and target == "registered-target"
            if not self.allowed:
                raise AccessDenied("拒绝")
            return self.generation, "active-profile"

    app = FastAPI()

    @app.exception_handler(AgentBridgeError)
    async def domain_error(_request, exc):
        return JSONResponse({"detail": exc.message}, status_code=exc.status_code)

    service = Service()
    app.include_router(create_completion_routes(service, Identity(), inbox))
    client = TestClient(app, headers={"user-agent": "AgentBridgeClient/1.0"})
    route = "/api/v1/agent-workspace/client/completions"
    first = client.get(route).json()["cursor"]
    result = Completion("session", "1", "success", "3", "受权限保护的正文")
    inbox.publish("owner", "dsh", "registered-target", "generation", result)
    inbox.publish("owner", "dsh", "registered-target", "generation", result)
    feed = client.get(route, params={"cursor": first}).json()
    event, = feed["events"]
    assert event["reply"] == "3"
    assert event["preview"] == "受权限保护的正文"
    assert client.get(route, params={"cursor": feed["cursor"]}).json()["events"] == []
    assert client.get(route, params={"cursor": first}, headers={"fixture-actor": "other"}).json()["events"] == []
    active = {"cursor": feed["cursor"], "pending": event["id"]}
    assert client.get(route, params=active).json()["revoked"] == []
    other = client.get(route, params=active, headers={"fixture-actor": "other"}).json()
    assert other["events"] == [] and other["revoked"] == [event["id"]]
    click = f"{route}/{event['id']}"
    assert client.get(click).json() == {"agent": "dsh", "session": "session", "profile": "active-profile"}
    assert client.get(click, headers={"fixture-actor": "other"}).status_code == 404
    assert client.get(click, headers={"user-agent": "ordinary-browser"}).status_code == 403
    assert client.get(click, headers={"origin": "http://other.example"}).status_code == 403
    same_origin = {"origin": "http://testserver"}
    with client.websocket_connect(f"{route}?cursor={first}", headers=same_origin) as socket:
        assert socket.receive_json() == {"status": 200, "data": feed}
    with client.websocket_connect(click, headers=same_origin) as socket:
        assert socket.receive_json() == {"status": 200, "data": client.get(click).json()}
    for headers in ({}, {"origin": "https://testserver"}, {"origin": "http://other.example"},
                    {**same_origin, "user-agent": "ordinary-browser"}):
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(route, headers=headers):
                pytest.fail("拒绝的握手不应建立连接")
    with client.websocket_connect(f"{route}?cursor={feed['cursor']}&pending={event['id']}", headers=same_origin) as socket:
        assert socket.receive_json()["data"]["revoked"] == []
    service.generation = "new-generation"
    assert client.get(route, params=active).json()["revoked"] == [event["id"]]
    assert client.get(route, params={"cursor": first}).json()["events"] == []
    assert client.get(click).status_code == 404
    service.generation = "generation"
    service.allowed = False
    assert client.get(route, params=active).json()["revoked"] == [event["id"]]
    assert client.get(click).status_code == 404
    with client.websocket_connect(click, headers=same_origin) as socket:
        assert socket.receive_json() == {"status": 404}


def test_inbox_drops_expired_receipts_and_bounds_replay():
    result = Completion("session", "1", "failure")
    expired = CompletionInbox(ttl=0)
    cursor, _ = expired.since("owner", "")
    expired.publish("owner", "dsh", "target", "generation", result)
    assert expired.since("owner", cursor)[1] == []

    inbox = CompletionInbox(capacity=1)
    cursor, _ = inbox.since("owner", "")
    inbox.publish("owner", "dsh", "target", "generation", result)
    first, = inbox.since("owner", cursor)[1]
    inbox.publish("owner", "dsh", "target", "generation", Completion("session", "2", "cancelled"))
    last, = inbox.since("owner", cursor)[1]
    assert inbox.get("owner", first.id) is None
    assert last.completion.turn == "2"
