"""Stage two quiescent DSH homes under the target Linux identity."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any


if __package__:
    from .merge_diagnostics import CONFLICT_CODES, diagnostic, parse_diagnostic, safe_errno
else:
    from merge_diagnostics import CONFLICT_CODES, diagnostic, parse_diagnostic, safe_errno


NODE_TIMEOUT_SECONDS = 120


class WorkerFailure(Exception):
    def __init__(self, reason, *, error=None, node_returncode=None, node_version=None):
        self.reason = reason
        self.error = error
        self.node_returncode = node_returncode
        self.node_version = node_version


@contextmanager
def _file_access(reason):
    try:
        yield
    except OSError as exc:
        raise WorkerFailure(reason, error=safe_errno(exc)) from exc


class MergeConflict(Exception):
    """The staged merge cannot uniquely preserve both inputs."""


def path_exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def relocate(path: str, source: Path, destination: Path) -> str:
    value = Path(path)
    if not value.is_absolute():
        return path
    if ".." in value.parts:
        raise MergeConflict("noncanonical_path")
    return str(destination / value.relative_to(source)) if value.is_relative_to(source) else path


def project_key(path: str) -> str:
    chunks = []
    for segment in re.split(r"[/\\:]+", path):
        data = segment.encode("utf-16-be")
        chars = [int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2)]
        chunks.append("".join(
            chr(code) if re.fullmatch(r"[a-zA-Z0-9._-]", chr(code)) else f"~{code:04X}"
            for code in chars
        ))
    return "--" + ("-".join(chunks).lstrip("-") or "root")[:251] + "--"


def _load(path: Path) -> Any:
    with _file_access("profile_read_failed"):
        return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    with _file_access("profile_write_failed"):
        path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def _skip(relative: Path) -> bool:
    parts = relative.parts
    return (
        relative.name == "pnpm-lock.yaml"
        or parts[:2] == ("storages", "session_projcache")
        or (parts[0] == "sessions" and relative.name == "session.lock")
        or (parts[0] == "profiles" and any(part in {"node_modules", ".plugin-manager"} for part in parts))
        or relative.name in {"agent-bridge-plugins.txt", ".agent-bridge-plugin-state.json"}
        or (len(parts) == 1 and relative.name.startswith("agent-bridge-"))
    )


def _copy(source: Path, target: Path, root: Path) -> None:
    with _file_access("directory_access_failed"):
        mode = source.lstat().st_mode
    if stat.S_ISDIR(mode):
        with _file_access("directory_access_failed"):
            target.mkdir(mode=0o700, exist_ok=True)
            for child in source.iterdir():
                if not _skip(child.relative_to(root)):
                    _copy(child, target / child.name, root)
    elif stat.S_ISREG(mode):
        with _file_access("profile_read_failed"):
            source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(source_fd, "rb") as src:
            details = os.fstat(src.fileno())
            if not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid():
                raise MergeConflict("unexpected_profile_file_owner_or_type")
            with _file_access("profile_write_failed"):
                target_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(target_fd, "wb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fchmod(dst.fileno(), stat.S_IMODE(details.st_mode) & 0o700)
    else:
        raise MergeConflict("unsupported_file_type")


def _log(command: Path, path: Path, sid: str, *move: str) -> dict:
    try:
        result = subprocess.run(
            ["node", str(command), str(path), sid, *move],
            capture_output=True,
            timeout=NODE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerFailure("node_timeout") from exc
    except OSError as exc:
        raise WorkerFailure("node_launch_failed", error=safe_errno(exc)) from exc
    if result.returncode:
        raw = result.stderr
        detail = parse_diagnostic(raw.decode("utf-8", "replace"), worker=False) if len(raw) <= 512 else None
        raise WorkerFailure(
            detail["reason"] if detail else "node_runtime_failed",
            error=detail.get("errno") if detail else None,
            node_returncode=result.returncode,
            node_version=detail.get("node_version") if detail else None,
        )
    return json.loads(result.stdout) if not move else {}


def _relocate_logs(tree: Path, source: Path, destination: Path, command: Path, set_phase) -> None:
    for directory in list((tree / "sessions").glob("*/*")):
        if not directory.is_dir():
            raise MergeConflict("invalid_session_directory")
        logs = sorted(directory.glob("session*.jsonl*"))
        if not logs:
            raise MergeConflict("missing_session_log")
        dirs = set()
        for log in logs:
            set_phase("session_inventory")
            cwd = _log(command, log, directory.name)["cwd"]
            if not Path(cwd).is_absolute() or project_key(cwd) != directory.parent.name:
                raise MergeConflict("invalid_session_cwd")
            moved = relocate(cwd, source, destination)
            dirs.add(moved)
            set_phase("session_rewrite")
            _log(command, log, directory.name, cwd, moved, str(source), str(destination))
        set_phase("session_inventory")
        if len(dirs) != 1:
            raise MergeConflict("inconsistent_session_generations")
        parent = directory.parent.with_name(project_key(dirs.pop()))
        if parent != directory.parent:
            new_dir = parent / directory.name
            if path_exists(new_dir):
                raise MergeConflict("duplicate_session")
            parent.mkdir(exist_ok=True)
            directory.rename(new_dir)
            if not any(directory.parent.iterdir()):
                directory.parent.rmdir()


def _file_note(paths: list[str]) -> str:
    if len(paths) == 1:
        title, object_, location, reference = "File referenced", "it", "this full path", "the reference"
    else:
        title, object_, location, reference = (
            f"{len(paths)} files referenced", "them", "these full paths", "the references",
        )
    return (f"[{title}: {', '.join(paths)}. The person points you to "
            f"{'this file' if len(paths) == 1 else 'these files'} on this computer: read "
            f"{object_} at {location} (your working folder may be another one). A task or message "
            f"you send a teammate from here carries {reference} by itself.]")


def _relocate_records(
    tree: Path, source: Path, destination: Path, manifest: dict[str, list],
) -> None:
    import yaml

    for patch_file in [tree / "cordis.patch.yml", *tree.glob("profiles/*/cordis.patch.yml")]:
        if not patch_file.is_file():
            continue
        text = patch_file.read_text()
        if str(source) not in text:
            continue
        try:
            patches = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise MergeConflict("unsupported_custom_dsh_patch") from exc
        for entry in patches:
            if entry.get("id") != "bots" or not isinstance(entry.get("config"), dict):
                continue
            config = entry["config"]
            if "workdir" in config:
                config["workdir"] = relocate(config["workdir"], source, destination)
            if "workdirs" in config:
                config["workdirs"] = {
                    handle: relocate(path, source, destination) for handle, path in config["workdirs"].items()
                }
        rewritten = yaml.safe_dump(patches, allow_unicode=True)
        if str(source) in rewritten:
            raise MergeConflict("unmapped_custom_dsh_patch")
        patch_file.write_text(rewritten)
    registry = tree / "storages/workspace.json"
    if registry.exists():
        stored = _load(registry)
        if stored.get("unit") != {"name": "workspace", "version": 2}:
            raise MergeConflict("unsupported_workspace_schema")
        for item in stored["tables"]["workspaces"].values():
            item["path"] = relocate(item["path"], source, destination)
        _write(registry, stored)
    cache = tree / "cache/bots"

    def relocate_files(rows):
        for row in rows:
            row["path"] = relocate(row["path"], source, destination)

    for filename, key in (("tickets.json", "tickets"), ("needs.json", "needs")):
        path = cache / filename
        if path.is_file():
            data = _load(path)
            if data.get("version") != 1:
                raise MergeConflict("unsupported_bot_board_schema")
            for item in data[key]:
                relocate_files(item.get("files", []))
                for report in item.get("reports", []):
                    relocate_files(report.get("files", []))
            _write(path, data)
    projects = cache / "projects.json"
    if projects.exists():
        value = _load(projects)
        for row in value["projects"]:
            row["dir"] = relocate(row["dir"], source, destination)
        _write(projects, value)
    native = cache / "cli-sessions.json"
    if native.exists():
        value = _load(native)
        for row in value.values():
            cwd = row["cwd"]
            if relocate(cwd, source, destination) != cwd and row["route"] not in {"claude-code", "antigravity"}:
                raise MergeConflict("unknown_native_session_provider")
            row["cwd"] = relocate(cwd, source, destination)
        _write(native, value)
    stream = cache / "messages.jsonl"
    if not stream.exists():
        return
    discussion = cache / "discussions.json"
    anchors = _load(discussion).get("anchors", {}) if discussion.is_file() else {}
    rows = [json.loads(line) for line in stream.read_text(encoding="utf-8").splitlines()]
    for row in rows:
        files = row.get("files", [])
        before = [file["path"] for file in files]
        relocate_files(files)
        relocate_files(row.get("delivered", []))
        after = [file["path"] for file in files]
        if before == after:
            continue
        provenance = {}
        session_id = row.get("sid")
        if session_id and re.fullmatch(r"p[a-z0-9]{8}", row.get("id", "")):
            provenance["messageId"] = "bots:panel:" + row["id"]
        elif row.get("via") and row.get("kind") == "user":
            anchor = anchors.get("msg:" + row["id"], {})
            session_id, seq = anchor.get("sessionId"), anchor.get("seq")
            if isinstance(session_id, str) and type(seq) is int and seq >= 0:
                provenance["seq"] = seq
        if provenance:
            manifest.setdefault(session_id, []).append({
                **provenance, "body": row["text"],
                "oldNote": _file_note(before), "newNote": _file_note(after),
            })
    stream.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


def _index_merge(dst: list[dict], src: list[dict], key: str) -> list[dict]:
    indexed = {row[key]: row for row in dst}
    if len(indexed) != len(dst):
        raise MergeConflict("duplicate_record")
    for entry in src:
        existing = indexed.get(entry[key])
        if existing is not None and existing != entry:
            raise MergeConflict("conflicting_record")
        indexed[entry[key]] = entry
    return list(indexed.values())


def _merge_workspace(target: Path, incoming: Path) -> None:
    left, right = _load(target), _load(incoming)
    workspaces = left["tables"]["workspaces"]
    by_path = {item["path"]: key for key, item in workspaces.items()}
    aliases = {}
    for key, item in right["tables"]["workspaces"].items():
        other = by_path.get(item["path"], key)
        aliases[key] = other
        if other in workspaces:
            current = workspaces[other]
            if (current["path"] != item["path"] or current.get("title") != item.get("title")
                    or (key in workspaces and workspaces[key] != item)):
                raise MergeConflict("conflicting_workspace")
            current["sessionIds"] = list(dict.fromkeys(current["sessionIds"] + item["sessionIds"]))
            for field, choose in (("createdAt", min), ("updatedAt", max)):
                if field in current and field in item:
                    current[field] = choose(current[field], item[field])
        else:
            workspaces[key] = item
    for key in ("workspaceIds", "archivedSessionIds", "pinnedSessionIds"):
        added = [aliases.get(x, x) for x in right["global"][key]] if key == "workspaceIds" else right["global"][key]
        left["global"][key] = list(dict.fromkeys(left["global"][key] + added))
    _write(target, left)


def _merge_bot_rosters(target: Path, incoming: Path) -> None:
    left, right = _load(target), _load(incoming)
    if left["version"] != right["version"]:
        raise MergeConflict("conflicting_bot_schema")
    handles = {row["handle"] for row in left["bots"]}
    primary = any(row["role"] == "primary" for row in left["bots"])
    for row in right["bots"]:
        if row in left["bots"]:
            continue
        if row["handle"] in handles or (primary and row["role"] == "primary"):
            raise MergeConflict("conflicting_bot_handle_or_primary")
        handles.add(row["handle"])
    left["bots"] = _index_merge(left["bots"], right["bots"], "id")
    _write(target, left)


def _require_quiescent_automation(tree: Path) -> None:
    schedule = tree / "storages/schedule.json"
    if schedule.is_file():
        rows = _load(schedule)["tables"]["tasks"].values()
        if any(row.get("status", "active") == "active" or row.get("pendingDelivery") for row in rows):
            raise MergeConflict("active_dsh_schedule")
    cache = tree / "cache/bots"
    tickets = cache / "tickets.json"
    if tickets.is_file() and any(not row.get("ended") for row in _load(tickets)["tickets"]):
        raise MergeConflict("open_bot_ticket")
    apps, bots = cache / "apps.json", cache / "bots.json"
    if apps.is_file() and bots.is_file():
        channel_templates = {"telegram", "discord", "feishu-chat", "slack-chat", "github-issues"}
        channels = {row["id"] for row in _load(apps)["apps"] if row["template"] in channel_templates}
        if any(connection.get("app") in channels
               for bot in _load(bots)["bots"] for connection in bot.get("connections", [])):
            raise MergeConflict("connected_bot_channel")


def _merge_collision(target: Path, incoming: Path, relative: str) -> None:
    if target.read_bytes() == incoming.read_bytes():
        return
    if relative == ".anonymous-user-id":
        return
    if relative == "storages/workspace.json":
        _merge_workspace(target, incoming)
    elif relative == "cache/bots/bots.json":
        _merge_bot_rosters(target, incoming)
    elif relative in {"cache/bots/images.json", "cache/bots/projects.json"}:
        key, identity = ("images", "attachmentId") if relative.endswith("images.json") else ("projects", "id")
        left, right = _load(target), _load(incoming)
        left[key] = _index_merge(left[key], right[key], identity)
        if key == "projects" and len({row["key"] for row in left[key]}) != len(left[key]):
            raise MergeConflict("conflicting_bot_project_key")
        _write(target, left)
    elif relative.endswith("cordis.patch.yml"):
        import yaml

        try:
            left, right = (yaml.safe_load(p.read_text()) for p in (target, incoming))
        except yaml.YAMLError as exc:
            raise MergeConflict("conflicting_custom_dsh_patch") from exc
        if left and right and left != right:
            raise MergeConflict("conflicting_custom_dsh_patch")
        if right and not left:
            shutil.copyfile(incoming, target)
    elif relative.endswith("/package.json") and relative.startswith("profiles/"):
        left, right = _load(target), _load(incoming)
        a, b = (value.pop("dependencies", {}) for value in (left, right))
        bundles = []
        for value in (left, right):
            bundles.extend(value.get("dsh", {}).get("profile", {}).pop("bundles", []))
        if left != right or any(name in a and a[name] != version for name, version in b.items()):
            raise MergeConflict("conflicting_plugin_config")
        left.setdefault("dsh", {}).setdefault("profile", {})["bundles"] = list(dict.fromkeys(bundles))
        _write(target, {**left, "dependencies": {**a, **b}})
    elif relative == ".credentials.yaml":
        import yaml

        left, right = (yaml.safe_load(p.read_text()) for p in (target, incoming))
        if left.get("version") != right.get("version") or set(left) - {"version", "refs", "records"} or set(right) - {"version", "refs", "records"}:
            raise MergeConflict("incompatible_credentials_format")
        for field in ("refs", "records"):
            first, second = left.get(field, {}), right.get(field, {})
            if any(key in first and first[key] != value for key, value in second.items()):
                raise MergeConflict("conflicting_credential_record")
            left[field] = {**first, **second}
        target.write_text(yaml.safe_dump(left))
    elif relative == "cache/bots/cli-sessions.json":
        left, right = _load(target), _load(incoming)
        if any(key in left and left[key] != row for key, row in right.items()):
            raise MergeConflict("conflicting_native_session")
        _write(target, {**left, **right})
    elif relative == "cache/bots/messages.jsonl":
        left, right = ([json.loads(line) for line in p.read_text().splitlines()] for p in (target, incoming))
        rows = _index_merge(left, right, "id")
        target.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    else:
        raise MergeConflict("conflicting_profile_file")


def _merge_tree(target: Path, incoming: Path, root: Path) -> None:
    for path in incoming.iterdir():
        out = target / path.name
        if not path_exists(out):
            path.rename(out)
        elif path.is_dir() and out.is_dir():
            if path.relative_to(root).match("sessions/*/*"):
                raise MergeConflict("duplicate_session")
            _merge_tree(out, path, root)
        elif path.is_file() and out.is_file():
            _merge_collision(out, path, path.relative_to(root).as_posix())
        else:
            raise MergeConflict("conflicting_file_type")


def _sync_stage(stage: Path) -> None:
    for directory, _, files in os.walk(stage, topdown=False):
        for name in files:
            fd = os.open(Path(directory) / name, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    parent_fd = os.open(stage.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def stage_profiles(dsh: Path, bots: Path, stage: Path, scratch: Path, *, set_phase=lambda _: None) -> None:
    command = Path(__file__).with_name("relocate-log.mjs")
    set_phase("source_paths")
    for root in (dsh, bots, stage, scratch):
        for ancestor in (root, *root.parents):
            if ancestor.is_symlink():
                raise MergeConflict("unsupported_profile_symlink")
    set_phase("stage_directory")
    with _file_access("directory_access_failed"):
        stage.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stage.mkdir(mode=0o700)
        scratch.mkdir(mode=0o700)
    set_phase("copy_dsh")
    if path_exists(dsh):
        _copy(dsh, stage, dsh)
    set_phase("copy_dshbot")
    _copy(bots, scratch, bots)
    manifest: dict[str, list] = {}
    for tree, source in ((stage, dsh), (scratch, bots)):
        set_phase("automation")
        _require_quiescent_automation(tree)
        set_phase("session_inventory")
        _relocate_logs(tree, source, stage, command, set_phase)
        set_phase("profile_records")
        _relocate_records(tree, source, stage, manifest)
    set_phase("profile_merge")
    _merge_tree(stage, scratch, scratch)
    set_phase("stage_publish")
    shutil.rmtree(scratch)
    _write(stage / ".agent-bridge-relocated-attachments.json", manifest)
    shutil.copyfile(Path(__file__).with_name("relocated-attachments.mjs"),
                    stage / "agent-bridge-relocated-attachments.mjs")
    set_phase("stage_sync")
    _sync_stage(stage)


def _main() -> int:
    import yaml

    phase = "source_paths"

    def set_phase(value):
        nonlocal phase
        phase = value

    os.umask(0o077)
    exit_code = 1
    error = None
    node_returncode = node_version = None
    try:
        stage_profiles(*(Path(arg) for arg in sys.argv[1:]), set_phase=set_phase)
    except MergeConflict as exc:
        code = str(exc)
        reason = code if code in CONFLICT_CODES else "worker_diagnostic_unavailable"
        if code in CONFLICT_CODES:
            print(code)
            exit_code = 2
    except WorkerFailure as exc:
        reason, error = exc.reason, exc.error
        node_returncode, node_version = exc.node_returncode, exc.node_version
    except OSError as exc:
        reason, error = "profile_io_failed", safe_errno(exc)
    except (ValueError, KeyError, AttributeError, TypeError, yaml.YAMLError):
        reason = "invalid_profile_structure"
    except Exception:
        reason = "worker_diagnostic_unavailable"
    else:
        return 0
    detail = diagnostic(reason, stage=phase, error=error, node_returncode=node_returncode, node_version=node_version)
    print(json.dumps(detail), file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(_main())
