"""Opt-in personal DSH profile cutover and legacy Web alias routing."""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from agent_bridge.agent_workspace.launcher import resolve_linux_identity
from agent_bridge.agent_workspace.safe_files import write_managed_json_atomic
from agent_bridge.agent_workspace.scopes import WORKSPACE_SCOPE_PERSONAL
from agent_bridge.agent_workspace.service import WorkspaceStartupError
from agent_bridge.core.domain import ValidationError
from agent_bridge.dsh.merge_diagnostics import CONFLICT_CODES, MergeTrace, logger
from agent_bridge.dsh.profile_merge_runner import run_profile_merge


class DshWorkspaceMerge:
    def __init__(self, paths, access, configs):
        self.root = paths.data_dir / "dsh-workspace-merge"
        self.access = access
        self.configs = configs
        self.candidate = contextvars.ContextVar("dsh_migration_candidate", default=None)

    def attach(self, dsh, bots):
        self.dsh = dsh
        self.bots = bots

    def _identity(self, user, *, required=True):
        user = self.dsh._require_user_id(user)
        group = self.access.actor_group_key(user, required=required)
        config = self.configs.group_config_for_runtime(group) if group else None
        if config is None:
            if required:
                raise ValidationError("请先配置小组的 DSH Linux 用户")
            return None
        try:
            return resolve_linux_identity(str(config.get("linux_user") or group), self.dsh._passwd_lookup)
        except ValidationError:
            if required:
                raise
            return None

    @staticmethod
    def _profile(identity, agent, user):
        return identity.home / ".config" / agent / user

    def _receipt(self, identity, user):
        key = self._key(f"{identity.uid}:{identity.home}:{user}")
        return self.root / f"{key}.json"

    @staticmethod
    def _key(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def _saved_root(self, identity, user):
        path = self._receipt(identity, user)
        try:
            receipt = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        stage = receipt["stage"]
        if not stage.startswith("profile-") or Path(stage).name != stage:
            raise ValidationError("DSH 迁移记录无效，请联系管理员")
        return self._stage_parent(identity, user) / stage

    def _legacy(self, identity, user):
        old = self._profile(identity, "dshbot", user)
        return (old.exists() or old.is_symlink()
                or self.bots._log_path("personal", user).exists()
                or self.bots._state_path("personal", user).exists())

    def status(self, user):
        identity = self._identity(user, required=False)
        if identity is None:
            return {"state": "unavailable"}
        if self._saved_root(identity, user) is not None:
            return {"state": "merged"}
        if user == identity.user:
            return {"state": "shared_profile_conflict"}
        if self._legacy(identity, user):
            return {"state": "confirmation_required"}
        return {"state": "unified"}

    def resolve(self, slug, user, scope):
        if slug == "dshbot" and scope == "personal" and self.status(user)["state"] in {"merged", "unified"}:
            return self.dsh
        return {"dsh": self.dsh, "dshbot": self.bots}[slug]

    def use_union(self, identity, owner, scope):
        if scope != "personal" or owner == identity.user:
            return False
        return (self.profile_override(identity, owner) is not None
                or not self._legacy(identity, owner))

    def profile_override(self, identity, owner):
        candidate = self.candidate.get()
        if candidate is not None and candidate[:2] == (identity.uid, owner):
            return candidate[2]
        return self._saved_root(identity, owner)

    def candidate_trace(self, identity, owner, scope) -> MergeTrace | None:
        candidate = self.candidate.get()
        if scope == "personal" and candidate is not None and candidate[:2] == (identity.uid, owner):
            return candidate[3]
        return None

    @contextlib.contextmanager
    def lock(self, user, scope):
        identity = self._identity(user)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # All personal and shared operations on this Linux home use the same lock.
        keys = sorted({self._key("actor:" + user), self._key(f"home:{identity.uid}:{identity.home.resolve()}")})
        with contextlib.ExitStack() as stack:
            for key in keys:
                handle = stack.enter_context((self.root / f"{key}.lock").open("a"))
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield identity

    def runtime_matches_profile(self, runtime, user, scope):
        if scope != "personal" or runtime is not self.dsh:
            return True
        identity = self._identity(user, required=False)
        snapshot = runtime._read_state(scope, user)
        if identity is None or snapshot is None:
            return False
        override = self.profile_override(identity, user)
        expected = override or self._profile(identity, "dsh", user)
        if snapshot.get("config_dir") != str(expected):
            return False
        return not self.use_union(identity, user, scope) or snapshot.get("unified_dsh_web") is True

    def prepare_runtime(self, runtime, user, scope):
        if not self.runtime_matches_profile(runtime, user, scope) and runtime._read_state(scope, user):
            runtime.stop_runtime(user, scope=scope)
            if runtime._read_state(scope, user):
                raise ValidationError("旧 DSH 工作台未停止，请稍后重试")

    def _stage_parent(self, identity, user):
        return identity.home / ".config" / "agent-bridge" / "dsh-merged" / user

    def prepare_projection(self, config_dir, identity):
        manifest = config_dir / ".agent-bridge-relocated-attachments.json"
        if not manifest.is_file() or manifest.is_symlink():
            return None
        plugin = config_dir / "agent-bridge-relocated-attachments.mjs"
        overlay = config_dir / "agent-bridge-attachment-projection.yml"
        write_managed_json_atomic(
            overlay,
            [{"insert": [{"id": "agent-bridge-relocated-attachments", "name": str(plugin),
                          "config": {"manifest": str(manifest)}}]}],
            uid=identity.uid,
            gid=identity.gid,
        )
        return overlay

    def confirm(self, user):
        trace = MergeTrace()
        logger.info("dsh_merge_started migration_id=%s", trace.migration_id)
        try:
            result = self._confirm(user, trace)
        except Exception as exc:
            trace.failed(exc)
            raise
        logger.info("dsh_merge_completed migration_id=%s state=%s", trace.migration_id, result["state"])
        return result

    def _confirm(self, user, trace: MergeTrace):
        with self.lock(user, "personal") as identity:
            trace.enter("source_check", "source_profile_unavailable")
            status = self.status(user)["state"]
            if status in {"merged", "unified"}:
                return {"state": status}
            if status != "confirmation_required":
                raise ValidationError("个人与共享 DSH 指向同一物理目录，不能仅为当前用户迁移")
            source = self._profile(identity, "dshbot", user)
            if not source.is_dir():
                raise ValidationError("历史 DSH Bot profile 不在当前 Linux 用户目录，请联系管理员核对归属")
            trace.enter("quiesce", "source_quiesce_failed")
            self._quiesce(user, identity, source)
            stage_parent = self._stage_parent(identity, user)
            suffix = trace.migration_id
            stage = stage_parent / ("profile-" + suffix)
            scratch = stage_parent / ("scratch-" + suffix)
            result = run_profile_merge(
                self.dsh._launcher, identity, source=self._profile(identity, "dsh", user),
                bots=source, stage=stage, scratch=scratch, trace=trace,
            )
            if result.returncode != 0:
                code = result.stdout.strip()
                detail = "invalid_profile"
                if result.returncode == 2 and not result.stdout_truncated and code in CONFLICT_CODES:
                    detail = code
                raise ValidationError(f"DSH 迁移未提交（{detail}）。原目录仍可用，可修正后重试")
            token = self.candidate.set((identity.uid, user, stage, trace))
            try:
                trace.enter("candidate_start", "candidate_start_failed")
                try:
                    self.dsh.ensure_running(user, redact_startup_failure=True)
                except WorkspaceStartupError:
                    raise
                except Exception as exc:
                    raise WorkspaceStartupError("candidate_start_failed") from exc
                if not self.runtime_matches_profile(self.dsh, user, "personal"):
                    raise ValidationError("合并后的 DSH 工作台未就绪")
                trace.enter("candidate_verify", "candidate_verify_failed")
                self._verify_bots(user)
                if self._identity(user) != identity:
                    raise ValidationError("迁移期间 Linux 用户归属发生变化，请重试")
                trace.enter("cutover", "cutover_failed")
                write_managed_json_atomic(
                    self._receipt(identity, user), {"stage": stage.name},
                    uid=os.geteuid(), gid=os.getegid(),
                )
                if self._saved_root(identity, user) != stage:
                    raise ValidationError("无法保存 DSH 迁移状态，请联系管理员")
                parent_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent_fd)
                except OSError:
                    self._receipt(identity, user).unlink()
                    raise
                finally:
                    os.close(parent_fd)
            except Exception:
                self.dsh.stop_runtime(user)
                raise
            finally:
                self.candidate.reset(token)
            return {"state": "merged"}

    def _verify_bots(self, user):
        target = self.dsh.require_runtime_target(user, scope="personal")
        authentication = self.dsh.workspace_auth(user, scope="personal")
        if target and authentication:
            path, query = authentication
            client = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
            try:
                with client.open(f"{target}{path}?{query}", timeout=5):
                    pass
                request = Request(f"{target}/__dsh_bots/state", headers={"Origin": target, "Referer": target + "/"})
                with client.open(request, timeout=5) as response:
                    if isinstance(json.load(response).get("bots"), list):
                        return
            except (ValueError, URLError, TimeoutError):
                pass
        raise ValidationError("合并后的工作台未能读取 Bots 状态，旧工作台保留，可重试")

    def _quiesce(self, user, identity, source):
        from agent_bridge.agent_workspace import process_tree

        for runtime in (self.dsh, self.bots):
            if runtime._read_state("personal", user):
                result = runtime.stop_runtime(user)
                if not result["stopped"] and runtime._read_state("personal", user):
                    raise ValidationError("仍有 DSH 进程写入源目录，请退出后重试")
        for root in (self._profile(identity, "dsh", user), source):
            remaining = process_tree.marked_pids(str(root), mark_env="DSH_HOME")
            if remaining:
                raise ValidationError("仍有 DSH 进程写入源目录，请退出后重试")


class PersonalDshRuntime:
    """Dispatch a business-user operation while retaining the physical-home lock."""

    def __init__(self, merge, slug, original):
        self.merge = merge
        self.slug = slug
        self.original = original

    @property
    def adapter(self):
        return self.original.adapter

    def workspace_url(self, scope):
        return self.original.workspace_url(scope)

    def list_runtimes(self, actor):
        return self.original.list_runtimes(actor)

    def _runtime(self, user, scope):
        return self.merge.resolve(self.slug, user, scope)

    def validate_workspace_selection(self, user, *, scope, **kwargs):
        return self._runtime(user, scope).validate_workspace_selection(user, scope=scope, **kwargs)

    def runtime_status(self, user, *, scope):
        return self._runtime(user, scope).runtime_status(user, scope=scope)

    def authorize_workspace(self, user, *, scope, **kwargs):
        with self.merge.lock(user, scope):
            runtime = self._runtime(user, scope)
            self.merge.prepare_runtime(runtime, user, scope)
            return runtime.authorize_workspace(user, scope=scope, **kwargs)

    def ensure_running(self, user, *, scope):
        with self.merge.lock(user, scope):
            runtime = self._runtime(user, scope)
            self.merge.prepare_runtime(runtime, user, scope)
            return runtime.ensure_running(user, scope=scope)

    def stop_runtime(self, user, *, scope):
        with self.merge.lock(user, scope):
            return self._runtime(user, scope).stop_runtime(user, scope=scope)

    def require_runtime_target(self, user, *, scope):
        runtime = self._runtime(user, scope)
        if not self.merge.runtime_matches_profile(runtime, user, scope):
            return None
        return runtime.require_runtime_target(user, scope=scope)

    def authorize_personal_runtime_target(self, user, target):
        scope = WORKSPACE_SCOPE_PERSONAL
        runtime = self._runtime(user, scope)
        if not self.merge.runtime_matches_profile(runtime, user, scope):
            return None
        return runtime.authorize_personal_runtime_target(user, target)

    def touch_runtime(self, user, *, scope):
        return self._runtime(user, scope).touch_runtime(user, scope=scope)

    def workspace_auth(self, user, *, scope):
        return self._runtime(user, scope).workspace_auth(user, scope=scope)


    def refresh_workspace_auth(self, user, *, scope):
        return self._runtime(user, scope).refresh_workspace_auth(user, scope=scope)
