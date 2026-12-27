from __future__ import annotations

import json
import shutil

import pytest

from agent_bridge.dsh.profile_merge import MergeConflict, project_key, stage_profiles


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")


def sample(home, name, *, bot=False):
    file = home / "bots/workspace" / f"{name}.txt"
    file.parent.mkdir(parents=True)
    file.write_text(name)
    sid = "session-" + name
    log = home / "sessions" / project_key(str(file.parent)) / sid / "session.v4.jsonl"
    header = {"type": "session", "version": 4, "id": sid, "cwd": str(file.parent)}
    save(log, header)
    event = json.dumps({"type": "user/message", "data": {"content": str(file)}}) + "\n"
    with log.open("a") as handle:
        handle.write(event)
    save(home / "storages/workspace.json", {
        "unit": {"name": "workspace", "version": 2},
        "global": {"initialized": True, "workspaceIds": [name], "archivedSessionIds": [], "pinnedSessionIds": []},
        "tables": {"workspaces": {name: {"path": str(file.parent), "sessionIds": [sid]}}},
    })
    if bot:
        save(home / "cache/bots/messages.jsonl", {
            "id": "p00000001", "sid": sid, "text": str(file), "files": [{"path": str(file)}],
        })
        save(home / "cache/bots/cli-sessions.json", {
            sid: {"cli": "native-id", "cwd": str(file.parent), "route": "antigravity"},
        })
    return log, event


@pytest.mark.skipif(shutil.which("node") is None, reason="DSH journal framing uses Node")
def test_merge_relocates_headers_and_bound_files_without_changing_events(tmp_path):
    root = tmp_path.resolve()
    normal, bot, stage = (root / name for name in ("dsh", "dshbot", "stage"))
    a, a_event = sample(normal, "normal")
    b, b_event = sample(bot, "bot", bot=True)
    stage_profiles(normal, bot, stage, root / "scratch")

    for original, event in ((a, a_event), (b, b_event)):
        moved = next((stage / "sessions").glob(f"*/{original.parent.name}/*.jsonl"))
        first, rest = moved.read_text().split("\n", 1)
        assert json.loads(first)["cwd"] == str(stage / "bots/workspace")
        assert rest == event
        assert original.is_file()
    registry = json.loads((stage / "storages/workspace.json").read_text())
    assert list(registry["tables"]["workspaces"]) == ["normal"]
    assert registry["tables"]["workspaces"]["normal"]["sessionIds"] == ["session-normal", "session-bot"]
    row = json.loads((stage / "cache/bots/messages.jsonl").read_text())
    assert row["text"] == str(bot / "bots/workspace/bot.txt")
    assert row["files"][0]["path"] == str(stage / "bots/workspace/bot.txt")
    manifest = json.loads((stage / ".agent-bridge-relocated-attachments.json").read_text())
    note = manifest["session-bot"][0]
    assert str(stage / "bots/workspace/bot.txt") in note["newNote"]
    pointers = json.loads((stage / "cache/bots/cli-sessions.json").read_text())
    assert pointers["session-bot"]["cli"] == "native-id"
    assert pointers["session-bot"]["cwd"] == str(stage / "bots/workspace")


def test_merge_refuses_conflict_and_can_retry_from_originals(tmp_path):
    root = tmp_path.resolve()
    normal, bot = root / "dsh", root / "dshbot"
    save(normal / "custom.json", {"first": True})
    save(bot / "custom.json", {"second": True})
    with pytest.raises(MergeConflict, match="conflicting_profile_file"):
        stage_profiles(normal, bot, root / "old-stage", root / "old-scratch")
    assert json.loads((normal / "custom.json").read_text()) == {"first": True}
    assert json.loads((bot / "custom.json").read_text()) == {"second": True}

    (bot / "custom.json").rename(bot / "other.json")
    stage = root / "new-stage"
    stage_profiles(normal, bot, stage, root / "new-scratch")
    assert (stage / "custom.json").exists()
    assert (stage / "other.json").exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="DSH journal framing uses Node")
def test_channel_attachment_requires_durable_anchor(tmp_path):
    root = tmp_path.resolve()
    bot = root / "old"
    sample(bot, "channel")
    original = str(bot / "bots/workspace/channel.txt")
    cache = bot / "cache/bots"
    save(cache / "discussions.json", {"anchors": {"msg:with-anchor": {"sessionId": "session-channel", "seq": 0}}})
    with (cache / "messages.jsonl").open("w") as handle:
        for key in ("with-anchor", "no-anchor"):
            handle.write(json.dumps({
                "id": key, "kind": "user", "via": "fixture", "text": original, "files": [{"path": original}],
            }) + "\n")
    stage = root / "stage"
    stage_profiles(root / "empty", bot, stage, root / "scratch")
    notes = json.loads((stage / ".agent-bridge-relocated-attachments.json").read_text())
    assert len(notes["session-channel"]) == 1
    assert notes["session-channel"][0]["seq"] == 0
    for line in (stage / "cache/bots/messages.jsonl").read_text().splitlines():
        assert json.loads(line)["text"] == original
