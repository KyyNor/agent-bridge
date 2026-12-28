"""Fixed diagnostic vocabulary for the DSH migration subprocesses."""

from __future__ import annotations

import errno
import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_bridge.agent_workspace.launcher import RunCommandResult

logger = logging.getLogger("agent_bridge.dsh.workspace_merge")

CONFLICT_CODES = frozenset({
    "noncanonical_path", "unexpected_profile_file_owner_or_type", "unsupported_file_type",
    "invalid_session_directory", "missing_session_log", "invalid_session_cwd",
    "inconsistent_session_generations", "duplicate_session", "unsupported_custom_dsh_patch",
    "unmapped_custom_dsh_patch", "unsupported_workspace_schema", "unsupported_bot_board_schema",
    "unknown_native_session_provider", "duplicate_record", "conflicting_record",
    "conflicting_workspace", "conflicting_bot_schema", "conflicting_bot_handle_or_primary",
    "active_dsh_schedule", "open_bot_ticket", "connected_bot_channel",
    "conflicting_bot_project_key", "conflicting_custom_dsh_patch", "conflicting_plugin_config",
    "incompatible_credentials_format", "conflicting_credential_record", "conflicting_native_session",
    "conflicting_profile_file", "conflicting_file_type", "unsupported_profile_symlink",
})
NODE_CODES = frozenset({
    "session_read_failed", "session_write_failed", "invalid_session_header",
    "invalid_session_event", "invalid_zstd_frame", "zstd_decode_failed",
    "zstd_encode_failed", "node_zstd_unavailable", "node_runtime_failed",
})
WORKER_CODES = CONFLICT_CODES | NODE_CODES | {
    "directory_access_failed", "profile_read_failed", "profile_write_failed",
    "profile_io_failed", "invalid_profile_structure", "node_launch_failed", "node_timeout",
    "worker_diagnostic_unavailable",
}
WORKER_STAGES = frozenset({
    "source_paths", "stage_directory", "copy_dsh", "copy_dshbot", "automation",
    "session_inventory", "session_rewrite", "profile_records", "profile_merge",
    "stage_publish", "stage_sync",
})
_SAFE_ERRNOS = frozenset(errno.errorcode.values())


def safe_errno(exc: BaseException) -> str | None:
    if isinstance(exc, OSError):
        return errno.errorcode.get(exc.errno)
    return None


def diagnostic(code: str, *, stage: str | None = None, error: str | None = None,
               node_returncode: int | None = None, node_version: str | None = None) -> dict:
    result = {"reason": code}
    if stage is not None:
        result["stage"] = stage
    if error is not None:
        result["errno"] = error
    if node_returncode is not None:
        result["node_returncode"] = node_returncode
    if node_version is not None:
        result["node_version"] = node_version
    return result


def parse_diagnostic(raw: str, *, worker: bool) -> dict | None:
    if len(raw) > 512:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    codes = WORKER_CODES if worker else NODE_CODES
    reason = value.get("reason")
    if not isinstance(reason, str) or reason not in codes:
        return None
    allowed = {"reason", "errno", "node_version"}
    if worker:
        allowed |= {"stage", "node_returncode"}
    if value.keys() - allowed:
        return None
    if worker:
        stage = value.get("stage")
        if not isinstance(stage, str) or stage not in WORKER_STAGES:
            return None
    if "errno" in value and (not isinstance(value["errno"], str) or value["errno"] not in _SAFE_ERRNOS):
        return None
    if "node_version" in value:
        version = value["node_version"]
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}", version):
            return None
    if "node_returncode" in value:
        status = value["node_returncode"]
        if type(status) is not int or not -255 <= status <= 255 or status == 0:
            return None
    return value


@dataclass
class MergeTrace:
    migration_id: str = field(default_factory=lambda: secrets.token_hex(12))
    stage: str = "lock"
    reason: str = "merge_lock_failed"
    worker_result: RunCommandResult | None = None

    def enter(self, stage: str, reason: str) -> None:
        self.stage = stage
        self.reason = reason
        self.worker_result = None

    def plugin_failed(self, reason: str, *, result: RunCommandResult | None = None, error: str | None = None) -> None:
        status = result.returncode if result is not None else None
        logger.warning(
            "dsh_merge_plugin_failed migration_id=%s stage=candidate_plugins reason=%s "
            "errno=%s exit_code=%s signal=%s timed_out=%s",
            self.migration_id, reason, error,
            status if status is not None and status >= 0 else None,
            -status if status is not None and status < 0 else None,
            result.timed_out if result is not None else False,
        )

    def failed(self, exc: BaseException) -> None:
        from agent_bridge.agent_workspace.service import WorkspaceStartupError

        fields = diagnostic(self.reason, stage=self.stage, error=safe_errno(exc) or safe_errno(exc.__cause__))
        result = self.worker_result
        status = node_status = None
        timed_out = False
        if isinstance(exc, WorkspaceStartupError):
            fields["reason"] = exc.reason
            status, timed_out = exc.returncode, exc.timed_out
        elif result is not None:
            status = result.returncode
            timed_out = result.timed_out
            if timed_out:
                fields["reason"] = "worker_timeout" if self.stage == "worker" else "python_probe_timeout"
            elif self.stage == "worker" and not result.stderr_truncated:
                fields = parse_diagnostic(result.stderr, worker=True) or fields
            node_status = fields.get("node_returncode")
            timed_out = timed_out or fields["reason"] == "node_timeout"
        logger.warning(
            "dsh_merge_failed migration_id=%s stage=%s reason=%s errno=%s "
            "exit_code=%s signal=%s node_exit_code=%s node_signal=%s timed_out=%s node_version=%s",
            self.migration_id, fields["stage"], fields["reason"], fields.get("errno"),
            status if status is not None and status >= 0 else None,
            -status if status is not None and status < 0 else None,
            node_status if node_status is not None and node_status >= 0 else None,
            -node_status if node_status is not None and node_status < 0 else None,
            timed_out, fields.get("node_version"),
        )
