"""远程浏览器容器生命周期、登录引导与 Selkies 代理测试。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import types
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import respx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import base64

from agent_bridge.agent_workspace.browser_service import (
    ALLOWED_NEXT_PREFIXES,
    BROWSER_BOOTSTRAP_PATH,
    BROWSER_BOOTSTRAP_TTL_SECONDS,
    BROWSER_CHROMIUM_LOCALE_FLAGS,
    BROWSER_CHROMIUM_APP_FLAG,
    BROWSER_CHROMIUM_POLICY_MOUNT_DIR,
    BROWSER_CHROMIUM_STARTUP_FLAGS,
    BROWSER_CHROMIUM_WRAPPER,
    BROWSER_CHROMIUM_D_UA_FILE,
    BROWSER_CLIENT_USER_AGENT,
    BROWSER_CONTAINER_ENV_WRAPPER,
    BROWSER_DOWNLOAD_DIRNAME,
    BROWSER_DESKTOP_ENV,
    BROWSER_DOWNLOAD_POLICY_FILENAME,
    BROWSER_FILE_MANAGER_ENV,
    BROWSER_LANGUAGE,
    BROWSER_LOCALE,
    BROWSER_MANAGED_CONFIG_REVISION,
    BROWSER_PROXY_PREFIX,
    BROWSER_STREAM_ENV,
    BROWSER_RESOLUTION_OPTIONS,
    BROWSER_UA_LAUNCH_FILENAME,
    DEFAULT_BROWSER_RESOLUTION,
    browser_resolution_env,
    normalize_browser_resolution,
    BROWSER_WM_RC_FILENAME,
    BROWSER_WM_RC_MOUNTS,
    CHROME_INSECURE_ORIGIN_FLAG,
    CHROME_SPKI_FLAG,
    PODMAN_STOP_GRACE_SECONDS,
    BrowserBootstrapTicketRegistry,
    BrowserContainerError,
    DockerCliBrowserRuntime,
    _basic_auth_header,
    _user_path_key,
    browser_download_dir,
    browser_download_policy,
    browser_ua_launch_script,
    browser_wm_rc_xml,
    certificate_spki_sha256_base64,
    chromium_insecure_secure_origin,
    chromium_launch_args,
    prepare_browser_download_dir,
    sanitize_browser_text,
)
from agent_bridge.api.workspace_browser_proxy import (
    SELKIES_CORE_JS_PATH,
    patch_selkies_core_js,
)
from agent_bridge.core.logging import redact_ticket_query
from agent_bridge.core.domain import BackendUnavailable, ValidationError


_THREAD_WAIT_TIMEOUT = 10.0


def _start_daemon_thread(target, *, name: str | None = None) -> threading.Thread:
    thread = threading.Thread(target=target, name=name, daemon=True)
    thread.start()
    return thread


def _join_daemon_threads(threads: list[threading.Thread | None], *, timeout: float = _THREAD_WAIT_TIMEOUT) -> None:
    for thread in threads:
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)


class FakeDocker:
    """内存 Docker CLI 替身：记录 run 参数并按容器 ID/名称模拟 inspect/remove。"""

    def __init__(
        self,
        *,
        available: bool = True,
        image_present: bool = True,
        runtime: str | None = None,
    ) -> None:
        self.available = available
        self.image_present = image_present
        self.runtime = runtime
        self.runs: list[dict] = []
        self.removed: list[str] = []
        self.containers: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.next_id = 1
        self.lock = threading.Lock()
        self.run_started = threading.Event()
        self.run_release = threading.Event()
        self.block_run = False
        self.run_barrier: threading.Barrier | None = None
        self.inspect_block_ref: str | None = None
        self.inspect_started = threading.Event()
        self.inspect_release = threading.Event()
        self.open_url_calls: list[dict] = []
        self.open_url_result = True
        self.block_open_url = False
        self.open_url_started = threading.Event()
        self.open_url_release = threading.Event()
        # 模拟真实 Chromium 访问 /agent-browser/bootstrap 消费票据；默认开启。
        self.ticket_consumer = None
        self.consume_open_url_ticket = True
        self.open_url_consume_delay = 0.0
        self.consumed_tickets: list[dict] = []

    def status(self) -> dict[str, object]:
        if not self.available:
            payload: dict[str, object] = {"available": False, "message": "Docker 不可用：daemon 未启动"}
            if self.runtime:
                payload["runtime"] = self.runtime
            return payload
        payload = {"available": True, "version": "29.8.2", "message": "本地 Docker 运行时已就绪"}
        if self.runtime:
            label = "Podman" if self.runtime == "podman" else "Docker"
            payload.update({"runtime": self.runtime, "message": f"本地 {label} 运行时已就绪"})
        return payload

    def image_exists(self, image: str) -> bool:
        return self.image_present

    def ensure_network(self, name: str, *, labels: dict[str, str] | None = None) -> None:
        with self.lock:
            self.networks[name] = {"labels": dict(labels or {})}

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        if self.run_barrier is not None:
            self.run_barrier.wait(timeout=_THREAD_WAIT_TIMEOUT)
        if self.block_run:
            self.run_started.set()
            assert self.run_release.wait(_THREAD_WAIT_TIMEOUT), "测试未释放 docker run"
        with self.lock:
            container_id = f"cid-{self.next_id}"
            self.next_id += 1
            self.runs.append({"container_id": container_id, "args": list(args)})
            self.containers[container_id] = {"args": list(args), "running": True}
            return container_id

    def _consume_ticket_from_url(self, url: str) -> None:
        if self.ticket_consumer is None:
            return
        values = parse_qs(urlsplit(url).query).get("ticket") or []
        if not values:
            return
        if self.open_url_consume_delay > 0:
            time.sleep(self.open_url_consume_delay)
        entry = self.ticket_consumer(values[0])
        if entry is not None:
            with self.lock:
                self.consumed_tickets.append(entry)

    def open_url(
        self,
        ref: str,
        url: str,
        *,
        uid: int,
        gid: int,
        chrome_spki: str | None = None,
        insecure_origin: str | None = None,
    ) -> bool:
        if self.block_open_url:
            self.open_url_started.set()
            assert self.open_url_release.wait(_THREAD_WAIT_TIMEOUT), "测试未释放 open_url"
        with self.lock:
            self.open_url_calls.append({
                "ref": ref,
                "url": url,
                "uid": uid,
                "gid": gid,
                "chrome_spki": chrome_spki,
                "insecure_origin": insecure_origin,
            })
            result = self.open_url_result
        if result and self.consume_open_url_ticket:
            if self.open_url_consume_delay > 0:
                # 模拟 Chromium 慢启动/异步导航：后台消费票据，不阻塞 open_url 返回。
                threading.Thread(
                    target=self._consume_ticket_from_url,
                    args=(url,),
                    daemon=True,
                ).start()
            else:
                self._consume_ticket_from_url(url)
        return result

    def inspect_running(self, ref: str) -> bool:
        if self.inspect_block_ref and ref == self.inspect_block_ref:
            self.inspect_started.set()
            assert self.inspect_release.wait(_THREAD_WAIT_TIMEOUT), "测试未释放 inspect"
        with self.lock:
            for container_id, info in self.containers.items():
                name = _arg_after(info["args"], "--name")
                if ref in {container_id, name}:
                    return bool(info["running"])
        return False

    def remove(self, ref: str) -> bool:
        with self.lock:
            for container_id, info in self.containers.items():
                name = _arg_after(info["args"], "--name")
                if ref in {container_id, name}:
                    self.removed.append(ref)
                    info["running"] = False
                    return True
        return True

    def list_ids(self, labels: dict[str, str]) -> list[str]:
        wanted = [f"{key}={value}" for key, value in labels.items()]
        with self.lock:
            ids = []
            for container_id, info in self.containers.items():
                if not info["running"]:
                    continue
                present = set()
                args = info["args"]
                for index, token in enumerate(args):
                    if token == "--label" and index + 1 < len(args):
                        present.add(args[index + 1])
                if all(item in present for item in wanted):
                    ids.append(container_id)
            return ids

    def logs(self, ref: str, *, lines: int = 30) -> str:
        return "ready"


def _arg_after(args: list[str], flag: str) -> str | None:
    for index, token in enumerate(args):
        if token == flag and index + 1 < len(args):
            return args[index + 1]
    return None


def _env_value(args: list[str], name: str) -> str | None:
    prefix = name + "="
    for index, token in enumerate(args):
        if token == "--env" and index + 1 < len(args) and args[index + 1].startswith(prefix):
            return args[index + 1][len(prefix):]
    return None


# 远程浏览器默认低画质 / 仅视频流的环境变量契约。
_EXPECTED_BROWSER_STREAM_ENV = {
    "SELKIES_VIDEO_CRF": "40,5-50",
    "SELKIES_FRAMERATE": "20,8-240",
    "SELKIES_AUDIO_ENABLED": "false|locked",
    "SELKIES_MICROPHONE_ENABLED": "false|locked",
    "NO_WEBCAM": "true",
    "SELKIES_WEBCAM_ENABLED": "false|locked",
    "NO_GAMEPAD": "true",
    "SELKIES_GAMEPAD_ENABLED": "false|locked",
    "SELKIES_ENABLE_SHARING": "true|locked",
    "SELKIES_ENABLE_SHARED": "false|locked",
    "SELKIES_ENABLE_PLAYER2": "false|locked",
    "SELKIES_ENABLE_PLAYER3": "false|locked",
    "SELKIES_ENABLE_PLAYER4": "false|locked",
    "SELKIES_ENABLE_COLLAB": "false|locked",
    "SELKIES_UI_LAYOUT": "default",
    "SELKIES_UI_SIDEBAR_SHOW_AUDIO_SETTINGS": "false",
    "SELKIES_UI_SIDEBAR_SHOW_SHARING": "false",
    "SELKIES_UI_SIDEBAR_SHOW_WEBCAM": "false",
    "SELKIES_UI_SIDEBAR_SHOW_GAMEPADS": "false",
}


def _chrome_cli_url(chrome_cli: str) -> str:
    """从 CHROME_CLI 末尾取出 chromeless ``--app=`` 引导 URL。"""
    last = chrome_cli.split(" ")[-1]
    assert last.startswith(BROWSER_CHROMIUM_APP_FLAG), last
    return last[len(BROWSER_CHROMIUM_APP_FLAG):]


def _assert_chromeless_env(args: list[str]) -> None:
    assert _env_value(args, "NO_DECOR") == "true"
    assert _env_value(args, "SELKIES_WM_DECORATIONS") is None


def _assert_browser_stream_env(
    args: list[str],
    *,
    resolution: str = DEFAULT_BROWSER_RESOLUTION,
) -> None:
    assert dict(BROWSER_STREAM_ENV) == _EXPECTED_BROWSER_STREAM_ENV
    for name, value in _EXPECTED_BROWSER_STREAM_ENV.items():
        assert _env_value(args, name) == value, name
    for name, value in browser_resolution_env(resolution):
        assert _env_value(args, name) == value, name
    if resolution == "auto":
        # Selkies 2.3.1 只要看到 SELKIES_MANUAL_WIDTH/HEIGHT 就会锁定手动分辨率，
        # 即使 SELKIES_MANUAL_RESOLUTION=false 也会忽略客户端 resize；auto 不得传宽高。
        assert _env_value(args, "SELKIES_MANUAL_WIDTH") is None
        assert _env_value(args, "SELKIES_MANUAL_HEIGHT") is None
        assert _env_value(args, "SELKIES_MANUAL_RESOLUTION") == "false"
    # 编码器保持镜像默认菜单；文件传输与剪贴板不被关闭。
    assert _env_value(args, "SELKIES_ENCODER") is None
    assert not any("SELKIES_ENCODER" in token for token in args)
    assert _env_value(args, "SELKIES_FILE_TRANSFERS") == "upload,download"
    assert _env_value(args, "SELKIES_UI_SIDEBAR_SHOW_FILES") == "true"
    assert _env_value(args, "SELKIES_ENABLE_CLIPBOARD") is None


def _make_passwd_lookup(home: Path):
    def lookup(user: str):
        return types.SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(home))

    return lookup


def _configure(service, *, home: Path, linux_user: str = "linuxgroup") -> None:
    service.access.upsert_group(actor="root", group_key="groupa", name="A 组")
    for user_id in ("user1", "user2"):
        service.access.create_user(actor="root", user_id=user_id)
        service.access.set_user_group(actor="root", user_id=user_id, group_key="groupa")
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="http://host.docker.internal:8765",
    )
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupa",
        linux_user=linux_user,
        default_model="gpt-x",
        api_key="sk-secret",
    )


def _install_fakes(service, *, home: Path, docker: FakeDocker | None = None) -> FakeDocker:
    fake_docker = docker or FakeDocker()
    service.browser._docker = fake_docker
    fake_docker.ticket_consumer = service.browser.consume_bootstrap_ticket
    service.browser._passwd_lookup = _make_passwd_lookup(home)
    service.browser._probe_http = lambda port, state=None: True
    service.browser._clear_availability_cache()
    return fake_docker


@pytest.fixture
def service(wm_paths):
    from agent_bridge.app.service import AgentBridgeService

    return AgentBridgeService.create(wm_paths, {"root"})


@pytest.fixture
def linux_home(tmp_path) -> Path:
    home = tmp_path / "linux-home"
    home.mkdir()
    return home


def test_bootstrap_ticket_is_one_time_scoped_and_expires() -> None:
    registry = BrowserBootstrapTicketRegistry(ttl_seconds=BROWSER_BOOTSTRAP_TTL_SECONDS)
    token = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace/")
    entry = registry.consume(token)
    assert entry == {
        "user_id": "user1",
        "user_name": "用户一",
        "next_path": "/agent-workspace/",
        "expires_at": entry["expires_at"],
    }
    assert registry.consume(token) is None
    # 同一用户重新签发会使旧票据失效
    first = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace-pi/")
    second = registry.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace-pi-shared/")
    assert registry.consume(first) is None
    assert registry.consume(second)["next_path"] == "/agent-workspace-pi-shared/"
    assert "/agent-workspace-orca/" in ALLOWED_NEXT_PREFIXES
    assert "/agent-workspace-orca-shared/" in ALLOWED_NEXT_PREFIXES
    orca_token = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace-orca/"
    )
    assert registry.consume(orca_token)["next_path"] == "/agent-workspace-orca/"
    for bad in ("https://evil.example/", "//evil.example/", "/agent-bridge/", "/agent-workspace"):
        with pytest.raises(ValidationError):
            registry.issue(user_id="user1", user_name="用户一", next_path=bad)
    short = BrowserBootstrapTicketRegistry(ttl_seconds=0.01)
    expired = short.issue(user_id="user1", user_name="用户一", next_path="/agent-workspace/")
    time.sleep(0.02)
    assert short.consume(expired) is None


def test_bootstrap_ticket_wait_tracks_consumption_revoke_and_timeout() -> None:
    registry = BrowserBootstrapTicketRegistry(ttl_seconds=BROWSER_BOOTSTRAP_TTL_SECONDS)
    consumed = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace/",
        track_consumption=True,
    )
    assert registry.consume(consumed)["next_path"] == "/agent-workspace/"
    # 消费发生在等待之前也能确认
    assert registry.wait_for_consumption(consumed, 0.1) is True

    revoked = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace-pi/",
        track_consumption=True,
    )
    registry.revoke(revoked)
    assert registry.consume(revoked) is None
    assert registry.wait_for_consumption(revoked, 0.1) is False

    timed_out = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace/",
        track_consumption=True,
    )
    assert registry.wait_for_consumption(timed_out, 0.02) is False
    registry.revoke(timed_out)
    assert registry.consume(timed_out) is None

    old = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace/",
        track_consumption=True,
    )
    new = registry.issue(
        user_id="user1", user_name="用户一", next_path="/agent-workspace-pi/",
        track_consumption=True,
    )
    assert registry.consume(old) is None
    assert registry.wait_for_consumption(old, 0.1) is False
    assert registry.consume(new)["next_path"] == "/agent-workspace-pi/"
    assert registry.wait_for_consumption(new, 0.1) is True

    for_revoke = registry.issue(
        user_id="user2", user_name="用户二", next_path="/agent-workspace/",
        track_consumption=True,
    )
    registry.revoke_for_user("user2")
    assert registry.wait_for_consumption(for_revoke, 0.1) is False


def test_ensure_session_launches_isolated_container_and_reuses(service, linux_home, wm_paths) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    first = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert first["browser_url"] == f"{BROWSER_PROXY_PREFIX}/"
    assert first["status"] == "running"
    assert first["linux_user"] == "linuxgroup"
    assert len(docker.runs) == 1
    args = docker.runs[0]["args"]
    # 资源限制与安全边界
    assert _arg_after(args, "--shm-size") == "1gb"
    assert _arg_after(args, "--memory") == "2048m"
    assert _arg_after(args, "--cpus") == "2"
    assert _arg_after(args, "--pids-limit") == "2048"
    assert _arg_after(args, "--security-opt") == "no-new-privileges"
    assert "--privileged" not in args
    assert not any("docker.sock" in token for token in args)
    assert _arg_after(args, "--name") and _arg_after(args, "--name").startswith("agent-bridge-browser-")
    port = int(_arg_after(args, "-p").split(":")[1])
    assert _arg_after(args, "-p") == f"127.0.0.1:{port}:3000"
    assert f"type=bind,src={linux_home},dst={linux_home}" in args
    profile_dir = service.browser._profile_dir("user1")
    assert profile_dir.is_dir()
    assert f"type=bind,src={profile_dir},dst=/config" in args
    assert "com.agent-bridge.managed=true" in args
    assert "com.agent-bridge.browser=true" in args
    network_name = _arg_after(args, "--network")
    assert network_name and network_name.startswith("agent-bridge-browser-net-")
    assert network_name in docker.networks
    env = {token.split("=", 1)[0]: token.split("=", 1)[1] for token in args if "=" in token and not token.startswith("--")}
    assert env["HARDEN_DESKTOP"] == "true"
    assert env["START_DOCKER"] == "false"
    assert env["SELKIES_MODE"] == "websockets"
    _assert_browser_stream_env(args)
    _assert_chromeless_env(args)
    # 远程浏览器容器默认中文语言环境（LinuxServer 入口按 LC_ALL 生成/派生 locale）。
    assert env["LANG"] == BROWSER_LOCALE == "zh_CN.UTF-8"
    assert env["LC_ALL"] == BROWSER_LOCALE
    assert env["LANGUAGE"] == BROWSER_LANGUAGE == "zh_CN:zh"
    # P1: Selkies 必须启用每次启动随机密码的 Basic Auth，密钥只经 0600 文件挂载。
    assert env["SELKIES_ENABLE_BASIC_AUTH"] == "true"
    assert env["CUSTOM_USER"] == "agent-bridge"
    assert env["SELKIES_BASIC_AUTH_PASSWORD_FILE"] == "/run/agent-bridge-selkies-password"
    assert "PASSWORD" not in env
    assert env["SELKIES_ALLOWED_ORIGINS"] == f"http://127.0.0.1:{port}"
    # HARDEN_DESKTOP 下显式恢复 Selkies 文件上传/下载与文件侧栏，其余 HARDEN 限制保持关闭。
    assert env["SELKIES_FILE_TRANSFERS"] == "upload,download"
    assert env["SELKIES_UI_SIDEBAR_SHOW_FILES"] == "true"
    assert "SELKIES_UI_SIDEBAR_SHOW_APPS" not in env
    # 窗口切换：Selkies 内建 WM + 桌面壳顶部任务栏，关闭装饰/菜单并挂载受管 rc.xml。
    assert env["SELKIES_WM"] == "true"
    assert env["SELKIES_DESKTOP"] == "true"
    assert env["SELKIES_SESSION_SWITCH"] == "false|locked"
    assert env["SELKIES_WM_BUTTONS"] == "none"
    assert env["SELKIES_WM_MENUS"] == "false"
    assert env["SELKIES_WM_KEYBINDS"] == "true"
    assert BROWSER_DESKTOP_ENV
    assert dict(BROWSER_DESKTOP_ENV)["SELKIES_DESKTOP_PANEL_POSITION"] == "top"
    for name, value in BROWSER_DESKTOP_ENV:
        assert env[name] == value, name
    assert env["SELKIES_DESKTOP_PANEL_HEIGHT"] == "26"
    wm_rc_path = service.browser._state_dir() / BROWSER_WM_RC_FILENAME
    assert wm_rc_path.is_file()
    assert wm_rc_path.stat().st_mode & 0o777 == 0o644
    assert wm_rc_path.read_text(encoding="utf-8") == browser_wm_rc_xml()
    for target in BROWSER_WM_RC_MOUNTS:
        assert f"type=bind,src={wm_rc_path},dst={target},readonly" in args
    # 隔离客户端 UA：一行脚本只读挂载到 /etc/chromium.d，不塞进未加引号的 CHROME_CLI。
    ua_launch_path = service.browser._state_dir() / BROWSER_UA_LAUNCH_FILENAME
    assert ua_launch_path.is_file()
    assert ua_launch_path.stat().st_mode & 0o777 == 0o644
    assert ua_launch_path.read_text(encoding="utf-8") == browser_ua_launch_script()
    assert BROWSER_MANAGED_CONFIG_REVISION == 9
    assert f"type=bind,src={ua_launch_path},dst={BROWSER_CHROMIUM_D_UA_FILE},readonly" in args
    assert BROWSER_CLIENT_USER_AGENT.endswith("AgentBridgeClient/1.0")
    assert "AgentBridgeClient/1.0" not in env["CHROME_CLI"]
    # 下载目录与 Selkies 侧栏文件浏览器共用 <linux home>/<业务用户 ID>/Downloads。
    expected_download_dir = linux_home / "user1" / "Downloads"
    assert expected_download_dir == browser_download_dir(linux_home, "user1")
    assert env[BROWSER_FILE_MANAGER_ENV] == str(expected_download_dir)
    assert expected_download_dir.is_dir()
    assert expected_download_dir.stat().st_uid == os.getuid()
    assert expected_download_dir.stat().st_gid == os.getgid()
    assert expected_download_dir.stat().st_mode & 0o700 == 0o700
    policy_dir = service.browser._policy_dir("user1")
    policy_file = policy_dir / BROWSER_DOWNLOAD_POLICY_FILENAME
    assert policy_dir.is_dir()
    assert policy_file.stat().st_mode & 0o777 == 0o600
    assert json.loads(policy_file.read_text(encoding="utf-8")) == browser_download_policy(
        expected_download_dir
    )
    assert (
        f"type=bind,src={policy_dir},dst={BROWSER_CHROMIUM_POLICY_MOUNT_DIR},readonly" in args
    )
    assert env["SUBFOLDER"] == BROWSER_PROXY_PREFIX
    state_path = service.browser._state_path("user1")
    assert state_path.exists()
    assert state_path.stat().st_mode & 0o777 == 0o600
    state = json.loads(state_path.read_text())
    secret_path = service.browser._secret_path("user1")
    assert secret_path.exists()
    assert secret_path.stat().st_mode & 0o777 == 0o600
    assert secret_path.read_text() == state["selkies_password"]
    assert f"type=bind,src={secret_path},dst=/run/agent-bridge-selkies-password,readonly" in args
    assert state["secret_file"] == str(secret_path)
    assert state["download_dir"] == str(expected_download_dir)
    assert state["download_policy_dir"] == str(policy_dir)
    assert state["file_manager_path"] == str(expected_download_dir)
    assert state["container_id"] == docker.runs[0]["container_id"]
    assert state["target_key"].startswith("dsh:personal:")
    assert state["image"] == "lscr.io/linuxserver/chromium:version-4e17f678"
    assert state["memory_mb"] == 2048 and state["cpus"] == 2.0
    chrome_cli = env["CHROME_CLI"]
    # 启动参数固定带 crash restore 抑制与中文界面语言，并以 --app= 打开 chromeless 窗口；
    # http 模式不追加证书公钥指纹放行参数。
    assert chrome_cli.startswith(BROWSER_CHROMIUM_STARTUP_FLAGS + " ")
    assert BROWSER_CHROMIUM_LOCALE_FLAGS in chrome_cli
    assert "--lang=zh-CN" in chrome_cli.split(" ")
    assert "--accept-lang=zh-CN,zh" in chrome_cli.split(" ")
    assert CHROME_SPKI_FLAG not in chrome_cli
    bootstrap_url = _chrome_cli_url(chrome_cli)
    assert chrome_cli.split(" ")[-1].startswith(BROWSER_CHROMIUM_APP_FLAG + "http://")
    assert bootstrap_url.startswith("http://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH)
    ticket = parse_qs(urlsplit(bootstrap_url).query)["ticket"][0]
    consumed = service.browser.consume_bootstrap_ticket(ticket)
    assert consumed["user_id"] == "user1"
    assert consumed["next_path"] == "/agent-workspace/"

    # 相同目标复用存量容器，不重复 docker run
    reused = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert reused["status"] == "running"
    assert len(docker.runs) == 1

    # 仅目标变化时复用同一容器，通过容器内 Chromium 打开新的引导 URL
    restarted = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="shared",
        profile_key=None,
        target_path="/agent-workspace-shared/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert restarted["target_path"] == "/agent-workspace-shared/"
    assert len(docker.runs) == 1
    assert docker.removed == []
    assert len(docker.open_url_calls) == 1
    switched_call = docker.open_url_calls[0]
    assert switched_call["ref"] == docker.runs[0]["container_id"]
    assert switched_call["uid"] == os.getuid() and switched_call["gid"] == os.getgid()
    switched_url = switched_call["url"]
    assert switched_url.startswith("http://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH)
    assert docker.consumed_tickets[-1]["next_path"] == "/agent-workspace-shared/"
    assert service.browser._secret_path("user1").exists()
    # 公开状态/会话响应与管理端列表都不返回 Selkies 密钥
    assert "selkies_password" not in restarted
    assert "selkies_password" not in json.dumps(service.browser.status("user1"))
    runtime_rows = service.browser.list_runtimes("root")
    assert runtime_rows and "selkies_password" not in runtime_rows[0]
    assert runtime_rows[0]["selkies_auth_enabled"] is True


def test_browser_download_dir_rejects_invalid_ids_symlinks_and_creates_owner_dirs(
    tmp_path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    uid, gid = os.getuid(), os.getgid()
    for bad in (
        "",
        "   ",
        " alice ",
        ".",
        "..",
        "a/b",
        "a\\b",
        "/etc",
        "alice bob",
        "alice\nbob",
        "bad\x00id",
        "../x",
    ):
        with pytest.raises(ValidationError):
            browser_download_dir(home, bad)
        with pytest.raises(ValidationError):
            prepare_browser_download_dir(home, bad, uid=uid, gid=gid)

    # <user_id> 子目录是软链：拒绝创建/chown，且不触碰软链目标。
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / "user1").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValidationError):
        prepare_browser_download_dir(home, "user1", uid=uid, gid=gid)
    assert list(outside.iterdir()) == []

    # Downloads 是软链：同样拒绝。
    (home / "user1").unlink()
    user_dir = home / "user1"
    user_dir.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (user_dir / "Downloads").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValidationError):
        prepare_browser_download_dir(home, "user1", uid=uid, gid=gid)
    assert list(target.iterdir()) == []

    # Downloads 是普通文件：拒绝。
    (user_dir / "Downloads").unlink()
    (user_dir / "Downloads").write_text("x", encoding="utf-8")
    with pytest.raises(ValidationError):
        prepare_browser_download_dir(home, "user1", uid=uid, gid=gid)
    (user_dir / "Downloads").unlink()

    # home 本身为软链：拒绝。
    home_link = tmp_path / "home-link"
    home_link.symlink_to(home, target_is_directory=True)
    with pytest.raises(ValidationError):
        prepare_browser_download_dir(home_link, "user1", uid=uid, gid=gid)

    # 缺失目录被安全创建，归属映射用户且属主可读写进入。
    created = prepare_browser_download_dir(home, "user1", uid=uid, gid=gid)
    assert created == home / "user1" / BROWSER_DOWNLOAD_DIRNAME
    info = created.stat()
    assert info.st_uid == uid and info.st_gid == gid
    assert info.st_mode & 0o700 == 0o700

    # 已存在目录缺少属主权限时补齐，不删除用户已有内容。
    (created / "keep.txt").write_text("keep", encoding="utf-8")
    created.chmod(0o555)
    prepare_browser_download_dir(home, "user1", uid=uid, gid=gid)
    assert created.stat().st_mode & 0o700 == 0o700
    assert (created / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_ensure_session_rejects_unsafe_download_dir_and_rebuilds_on_home_change(
    service, linux_home, tmp_path
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    outside = tmp_path / "outside"
    outside.mkdir()
    (linux_home / "user1").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValidationError, match="软链|不安全"):
        service.browser.ensure_session(
            "user1",
            user_name="用户一",
            agent="dsh",
            scope="personal",
            profile_key=None,
            target_path="/agent-workspace/",
        )
    assert docker.runs == []
    assert not (outside / "Downloads").exists()
    assert service.browser._read_state("user1") is None
    (linux_home / "user1").unlink()

    # 正常启动后记录下载目录、策略文件与侧栏路径。
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1
    state = service.browser._read_state("user1")
    assert state["download_dir"] == str(linux_home / "user1" / "Downloads")
    assert state["file_manager_path"] == state["download_dir"]
    policy_dir = service.browser._policy_dir("user1")
    policy_file = policy_dir / BROWSER_DOWNLOAD_POLICY_FILENAME
    assert json.loads(policy_file.read_text(encoding="utf-8"))["DownloadDirectory"] == state[
        "download_dir"
    ]

    # 同一目标与目标切换复用容器时不删除策略目录。
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="shared",
        profile_key=None,
        target_path="/agent-workspace-shared/",
    )
    assert len(docker.runs) == 1
    assert policy_file.exists()

    # Linux home 变化 → 下载目录变化 → config_digest 变化，必须重建容器并更新策略。
    new_home = tmp_path / "new-home"
    new_home.mkdir()
    service.browser._passwd_lookup = _make_passwd_lookup(new_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="shared",
        profile_key=None,
        target_path="/agent-workspace-shared/",
    )
    assert len(docker.runs) == 2
    new_state = service.browser._read_state("user1")
    new_download = new_home / "user1" / "Downloads"
    assert new_state["download_dir"] == str(new_download)
    assert new_download.is_dir()
    assert json.loads(policy_file.read_text(encoding="utf-8"))["DownloadDirectory"] == str(
        new_download
    )

    # 停止会话清理策略目录与运行状态，但保留用户下载目录与文件。
    (new_download / "downloaded.txt").write_text("payload", encoding="utf-8")
    assert service.browser.stop_user_session("user1")["stopped"] is True
    assert not policy_dir.exists()
    assert (new_download / "downloaded.txt").read_text(encoding="utf-8") == "payload"
    assert service.browser._read_state("user1") is None


def test_recover_and_stop_all_remove_download_policy_leftovers(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    policy_dir = service.browser._policy_dir("user1")
    assert policy_dir.is_dir()
    service.browser.recover()
    assert not policy_dir.exists()
    assert not service.browser._policy_root_dir().exists()
    assert (linux_home / "user1" / "Downloads").is_dir()
    # 重建后 stop_all 同步清理。
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert policy_dir.is_dir()
    service.browser.stop_all()
    assert not policy_dir.exists()
    assert not service.browser._policy_root_dir().exists()
    assert linux_home.exists()


def test_target_switch_reuses_container_across_agent_scope_profile_and_runtime(
    service, linux_home
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    first = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    initial_state = service.browser._read_state("user1")
    container_id = initial_state["container_id"]
    port = initial_state["port"]
    password = initial_state["selkies_password"]
    started_at = initial_state["started_at"]
    old_last_access = time.time() - 120.0
    initial_state["last_access_at"] = old_last_access
    service.browser._write_state("user1", initial_state)
    assert first["agent"] == "orca"
    assert len(docker.runs) == 1
    first_ticket = parse_qs(
        urlsplit(_chrome_cli_url(_env_value(docker.runs[0]["args"], "CHROME_CLI"))).query
    )["ticket"][0]

    switches = [
        ("dsh", "personal", None, "/agent-workspace/", "2026-12-22T01:00:00+00:00"),
        ("pi", "personal", "profile-a", "/agent-workspace-pi/", "2026-12-22T02:00:00+00:00"),
        ("dsh", "shared", None, "/agent-workspace-shared/", "2026-12-22T03:00:00+00:00"),
    ]
    for index, (agent, scope, profile_key, target_path, runtime_started_at) in enumerate(
        switches, start=1
    ):
        payload = service.browser.ensure_session(
            "user1",
            user_name="用户一",
            agent=agent,
            scope=scope,
            profile_key=profile_key,
            target_path=target_path,
            runtime_started_at=runtime_started_at,
        )
        assert payload["status"] == "running"
        assert payload["agent"] == agent
        assert payload["scope"] == scope
        assert payload["profile_key"] == profile_key
        assert payload["target_path"] == target_path
        # 容器与 Chromium 进程不重建：没有新的 run、没有 remove
        assert len(docker.runs) == 1
        assert docker.removed == []
        assert len(docker.open_url_calls) == index
        call = docker.open_url_calls[-1]
        assert call["ref"] == container_id
        assert call["uid"] == os.getuid() and call["gid"] == os.getgid()
        assert call["url"].startswith(
            "http://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH
        )
        # 新票据由模拟的 Chromium 引导消费并绑定新目标，旧票据被撤销
        assert docker.consumed_tickets[-1]["next_path"] == target_path
        if index == 1:
            assert service.browser.consume_bootstrap_ticket(first_ticket) is None
        state = service.browser._read_state("user1")
        assert state["last_access_at"] > old_last_access
        assert state["last_access_at"] >= started_at
        assert state["container_id"] == container_id
        assert state["port"] == port
        assert state["selkies_password"] == password
        assert state["started_at"] == started_at
        assert state["agent"] == agent
        assert state["scope"] == scope
        assert state["profile_key"] == profile_key
        assert state["runtime_started_at"] == runtime_started_at
        assert state["target_path"] == target_path
        assert state["target_key"] == f"{agent}:{scope}:{profile_key or ''}:{runtime_started_at}"

    # 同一目标再次进入：不重复导航
    same = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="shared",
        profile_key=None,
        target_path="/agent-workspace-shared/",
        runtime_started_at="2026-12-22T03:00:00+00:00",
    )
    assert same["target_path"] == "/agent-workspace-shared/"
    assert len(docker.open_url_calls) == 3
    assert len(docker.runs) == 1


def test_target_switch_rebuilds_when_group_or_linux_user_or_config_changes(
    service, linux_home
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
    )
    assert len(docker.runs) == 1

    # group_key 变化（即使 linux_user 相同）必须重建
    service.access.upsert_group(actor="root", group_key="groupb", name="B 组")
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupb",
        linux_user="linuxgroup",
        default_model="gpt-x",
        api_key="sk-secret",
    )
    service.access.set_user_group(actor="root", user_id="user1", group_key="groupb")
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert docker.open_url_calls == []
    assert service.browser._read_state("user1")["group_key"] == "groupb"
    assert docker.containers[docker.runs[0]["container_id"]]["running"] is False

    # linux_user 变化必须重建
    service.dsh_configs.save_group_config(
        "root",
        group_key="groupb",
        linux_user="otherlinux",
        default_model="gpt-x",
        api_key="sk-secret",
    )
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 3
    assert docker.open_url_calls == []
    assert service.browser._read_state("user1")["linux_user"] == "otherlinux"

    # config_digest（镜像/资源/内部地址/SPKI）变化必须重建
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="http://host.docker.internal:8765",
        browser_memory_mb=1024,
    )
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 4
    assert docker.open_url_calls == []


def test_target_switch_rebuilds_when_container_dead_unhealthy_or_stopping(
    service, linux_home
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
    )
    first_id = docker.runs[0]["container_id"]

    # 容器已停止：按原逻辑回收并重建
    docker.containers[first_id]["running"] = False
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert docker.open_url_calls == []
    assert first_id in docker.removed
    second_id = docker.runs[1]["container_id"]

    # 容器存活但 Selkies 不健康：按原逻辑重建（仅让旧容器探测失败）
    service.browser._probe_http = (
        lambda port, state=None: (state or {}).get("container_id") != second_id
    )
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="pi",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-pi/",
    )
    assert len(docker.runs) == 3
    assert docker.open_url_calls == []
    assert second_id in docker.removed
    service.browser._probe_http = lambda port, state=None: True
    third_id = docker.runs[2]["container_id"]

    # 正在停止：等待停止完成后重建，不复用即将被停止的容器
    entered = threading.Event()
    release = threading.Event()
    original_remove = docker.remove

    def blocking_remove(ref: str) -> bool:
        entered.set()
        assert release.wait(_THREAD_WAIT_TIMEOUT), "测试未释放 remove"
        return original_remove(ref)

    docker.remove = blocking_remove
    stop_result: dict = {}
    session_result: dict = {}
    session_errors: list[BaseException] = []
    stop_thread: threading.Thread | None = None
    session_thread: threading.Thread | None = None

    def run_stop() -> None:
        stop_result["payload"] = service.browser.stop_user_session("user1")

    def run_session() -> None:
        try:
            session_result["payload"] = service.browser.ensure_session(
                "user1",
                user_name="用户一",
                agent="dsh",
                scope="shared",
                profile_key=None,
                target_path="/agent-workspace-shared/",
            )
        except BaseException as exc:  # noqa: BLE001 - 测试收集线程异常
            session_errors.append(exc)

    try:
        stop_thread = _start_daemon_thread(run_stop, name="browser-stop")
        assert entered.wait(_THREAD_WAIT_TIMEOUT)
        assert service.browser.is_stopping("user1") is True
        session_thread = _start_daemon_thread(run_session, name="browser-session")
        time.sleep(0.2)
        assert session_thread.is_alive(), "停止进行中不应复用或重建容器"
    finally:
        release.set()
        _join_daemon_threads([stop_thread, session_thread])
        docker.remove = original_remove
    assert not session_errors
    assert stop_result["payload"] == {"user_id": "user1", "stopped": True}
    assert session_result["payload"]["status"] == "running"
    assert session_result["payload"]["target_path"] == "/agent-workspace-shared/"
    assert len(docker.runs) == 4
    assert docker.open_url_calls == []
    assert third_id in docker.removed
    assert service.browser._read_state("user1")["container_id"] == docker.runs[3]["container_id"]


def test_target_switch_navigation_failure_falls_back_to_rebuild(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
    )
    first_id = docker.runs[0]["container_id"]

    # 容器内导航命令返回失败：回收重建，仍能打开新目标
    docker.open_url_result = False
    payload = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert payload["status"] == "running"
    assert payload["target_path"] == "/agent-workspace/"
    assert len(docker.runs) == 2
    assert len(docker.open_url_calls) == 1
    assert first_id in docker.removed
    new_cli = _env_value(docker.runs[1]["args"], "CHROME_CLI")
    new_ticket = parse_qs(urlsplit(_chrome_cli_url(new_cli)).query)["ticket"][0]
    assert service.browser.consume_bootstrap_ticket(new_ticket)["next_path"] == "/agent-workspace/"

    # exec 抛异常同样回落到重建
    def exploding_open_url(*args, **kwargs):
        raise RuntimeError("exec failed")

    docker.open_url = exploding_open_url
    payload = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="pi",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-pi/",
    )
    assert payload["status"] == "running"
    assert len(docker.runs) == 3
    assert docker.runs[1]["container_id"] in docker.removed


def test_target_switch_requires_ticket_consumption_before_updating_state(
    service, linux_home, monkeypatch
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    first_id = docker.runs[0]["container_id"]
    state = service.browser._read_state("user1")
    # 模拟 detached exec 返回 0，但容器内 wrapper/Chromium 实际未导航（票据未消费）
    docker.consume_open_url_ticket = False
    monkeypatch.setattr(
        "agent_bridge.agent_workspace.browser_service.BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS",
        0.2,
    )
    switched = service.browser._switch_target(
        "user1",
        state=dict(state),
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        target_key="dsh:personal::2026-12-22T01:00:00+00:00",
        runtime_started_at="2026-12-22T01:00:00+00:00",
        identity=types.SimpleNamespace(uid=os.getuid(), gid=os.getgid()),
        internal_base="http://host.docker.internal:8765",
    )
    assert switched is None
    # 未确认成功：不更新状态、撤销未消费票据
    unchanged = service.browser._read_state("user1")
    assert unchanged["agent"] == "orca"
    assert unchanged["target_path"] == "/agent-workspace-orca/"
    assert unchanged["target_key"] == state["target_key"]
    unused_ticket = parse_qs(urlsplit(docker.open_url_calls[-1]["url"]).query)["ticket"][0]
    assert service.browser.consume_bootstrap_ticket(unused_ticket) is None

    # ensure_session 在票据未消费时回落重建，仍能进入新目标
    payload = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T01:00:00+00:00",
    )
    assert payload["status"] == "running"
    assert payload["target_path"] == "/agent-workspace/"
    assert len(docker.runs) == 2
    assert first_id in docker.removed
    new_cli = _env_value(docker.runs[1]["args"], "CHROME_CLI")
    new_ticket = parse_qs(urlsplit(_chrome_cli_url(new_cli)).query)["ticket"][0]
    assert service.browser.consume_bootstrap_ticket(new_ticket)["next_path"] == "/agent-workspace/"

    # Chromium 慢启动/崩溃后重启：open_url 异步返回，但票据在超时内被消费则复用成功
    docker.consume_open_url_ticket = True
    docker.open_url_consume_delay = 0.1
    monkeypatch.setattr(
        "agent_bridge.agent_workspace.browser_service.BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS",
        1.0,
    )
    slow = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="pi",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-pi/",
        runtime_started_at="2026-12-22T02:00:00+00:00",
    )
    assert slow["status"] == "running"
    assert slow["target_path"] == "/agent-workspace-pi/"
    assert len(docker.runs) == 2
    assert docker.consumed_tickets[-1]["next_path"] == "/agent-workspace-pi/"


def test_stop_cooldown_then_ensure_session_rebuilds(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
    )
    original_remove = docker.remove
    docker.remove = lambda ref: False
    stopped = service.browser.stop_user_session("user1")
    assert stopped["stopped"] is False
    assert service.browser.is_stopping("user1") is True
    # 停止失败进入冷却：再次进入不得复用残留容器，应清理后重建并清除冷却
    docker.remove = original_remove
    payload = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
    )
    assert payload["status"] == "running"
    assert payload["target_path"] == "/agent-workspace/"
    assert len(docker.runs) == 2
    assert docker.open_url_calls == []
    assert service.browser.is_stopping("user1") is False
    assert service.browser._read_state("user1")["container_id"] == docker.runs[1]["container_id"]


def test_concurrent_target_switch_same_user_is_serialized(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="orca",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-orca/",
    )
    docker.block_open_url = True
    results: list[dict] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            results.append(service.browser.ensure_session(
                "user1",
                user_name="用户一",
                agent="dsh",
                scope="personal",
                profile_key=None,
                target_path="/agent-workspace/",
                runtime_started_at="2026-12-22T01:00:00+00:00",
            ))
        except BaseException as exc:  # noqa: BLE001 - 测试收集线程异常
            errors.append(exc)

    first: threading.Thread | None = None
    second: threading.Thread | None = None
    try:
        first = _start_daemon_thread(call, name="browser-switch-first")
        assert docker.open_url_started.wait(_THREAD_WAIT_TIMEOUT)
        second = _start_daemon_thread(call, name="browser-switch-second")
        time.sleep(0.2)
        assert second.is_alive(), "同一用户的并发目标切换必须被用户锁串行化"
    finally:
        docker.open_url_release.set()
        _join_daemon_threads([first, second])
    assert not errors
    assert len(results) == 2
    assert all(item["target_path"] == "/agent-workspace/" for item in results)
    assert len(docker.runs) == 1
    assert docker.removed == []
    assert len(docker.open_url_calls) == 1


def test_concurrent_same_user_session_only_starts_one_container(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    docker.block_run = True
    results: list[dict] = []
    errors: list[BaseException] = []

    def call() -> None:
        try:
            results.append(service.browser.ensure_session(
                "user1",
                user_name="用户一",
                agent="dsh",
                scope="personal",
                profile_key=None,
                target_path="/agent-workspace/",
            ))
        except BaseException as exc:  # noqa: BLE001 - 测试收集线程异常
            errors.append(exc)

    first: threading.Thread | None = None
    second: threading.Thread | None = None
    try:
        first = _start_daemon_thread(call, name="browser-start-first")
        assert docker.run_started.wait(_THREAD_WAIT_TIMEOUT)
        second = _start_daemon_thread(call, name="browser-start-second")
        time.sleep(0.1)
    finally:
        docker.run_release.set()
        _join_daemon_threads([first, second])
    assert not errors
    assert len(results) == 2
    assert all(item["status"] == "running" for item in results)
    assert len(docker.runs) == 1


def test_concurrent_different_users_get_distinct_ports(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    docker.run_barrier = threading.Barrier(2)
    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def call(user_id: str) -> None:
        try:
            results[user_id] = service.browser.ensure_session(
                user_id,
                user_name=user_id,
                agent="dsh",
                scope="personal",
                profile_key=None,
                target_path="/agent-workspace/",
            )
        except BaseException as exc:  # noqa: BLE001 - 测试收集线程异常
            errors.append(exc)

    threads: list[threading.Thread] = []
    try:
        for uid in ("user1", "user2"):
            threads.append(
                _start_daemon_thread(lambda uid=uid: call(uid), name=f"browser-port-{uid}")
            )
    finally:
        for thread in threads:
            thread.join(timeout=_THREAD_WAIT_TIMEOUT)
        if any(thread.is_alive() for thread in threads) and docker.run_barrier is not None:
            docker.run_barrier.abort()
            _join_daemon_threads(list(threads))
    assert not errors
    assert set(results) == {"user1", "user2"}
    assert len(docker.runs) == 2
    state_ports = {
        service.browser._read_state(uid)["port"] for uid in ("user1", "user2")
    }
    assert len(state_ports) == 2
    assert min(state_ports) >= 48900 and max(state_ports) < 48950


def test_slow_inspect_for_one_user_does_not_block_another(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    for uid in ("user1", "user2"):
        service.browser.ensure_session(
            uid, user_name=uid, agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )
    user1_container = service.browser._read_state("user1")["container_id"]
    docker.inspect_block_ref = user1_container
    user1_result: list[str | None] = []
    user2_result: list[str | None] = []

    def call_user1() -> None:
        user1_result.append(service.browser.require_target("user1"))

    first: threading.Thread | None = None
    second: threading.Thread | None = None
    try:
        first = _start_daemon_thread(call_user1, name="browser-inspect-user1")
        assert docker.inspect_started.wait(_THREAD_WAIT_TIMEOUT)
        second = _start_daemon_thread(
            lambda: user2_result.append(service.browser.require_target("user2")),
            name="browser-inspect-user2",
        )
        second.join(timeout=_THREAD_WAIT_TIMEOUT)
        assert not second.is_alive(), "user1 的慢 inspect 阻塞了 user2 的代理目标解析"
        assert user2_result and user2_result[0] is not None
    finally:
        docker.inspect_release.set()
        _join_daemon_threads([first, second])
    assert user1_result and user1_result[0] is not None


def test_config_change_and_disable_rebuild_or_reject_existing_container(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1

    # 修改影响容器启动的配置后，再次进入必须重建容器
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="http://host.docker.internal:8765",
        browser_memory_mb=1024,
        browser_cpus=3,
    )
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert _arg_after(docker.runs[1]["args"], "--memory") == "1024m"
    assert _arg_after(docker.runs[1]["args"], "--cpus") == "3"
    assert docker.containers[docker.runs[0]["container_id"]]["running"] is False

    # 组级 Linux 用户变化后也必须重建容器
    service.dsh_configs.save_group_config(
        "root", group_key="groupa", linux_user="otherlinux", default_model="gpt-x", api_key="sk-secret",
    )
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 3
    assert service.browser._read_state("user1")["linux_user"] == "otherlinux"

    # 关闭开关后：已有容器经代理访问时被拒绝并清理，再次会话启动明确失败
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_enabled=False,
    )
    assert service.browser.require_target("user1") is None
    assert service.browser._read_state("user1") is None
    assert not service.browser._secret_path("user1").exists()
    assert docker.containers[docker.runs[2]["container_id"]]["running"] is False
    with pytest.raises(ValidationError, match="关闭"):
        service.browser.ensure_session(
            "user1", user_name="用户一", agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )


def test_user_path_key_is_injective_and_log_redacts_ticket() -> None:
    assert _user_path_key("a:b") != _user_path_key("a_b")
    assert _user_path_key("a:b") == _user_path_key("a:b")
    assert _basic_auth_header("pw") == "Basic " + base64.b64encode(b"agent-bridge:pw").decode()
    redacted = redact_ticket_query('/agent-browser/bootstrap?ticket=secret123&x=1 failed')
    assert "secret123" not in redacted
    assert "ticket=***" in redacted


def test_idle_reaper_stops_expired_container_and_touch_keeps_it(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    state = service.browser._read_state("user1")
    state["last_access_at"] = time.time() - 31 * 60
    service.browser._write_state("user1", state)
    # 通过代理访问刷新活跃时间，不回收
    target = service.browser.require_target("user1")
    assert target is not None
    assert service.browser.stop_idle_expired() == []
    assert len(docker.runs) == 1

    state = service.browser._read_state("user1")
    state["last_access_at"] = time.time() - 31 * 60
    service.browser._write_state("user1", state)
    ticket = parse_qs(urlsplit(_chrome_cli_url(_env_value(docker.runs[0]["args"], "CHROME_CLI"))).query)["ticket"][0]
    assert service.browser.stop_idle_expired() == ["user1"]
    assert service.browser._read_state("user1") is None
    assert not service.browser._secret_path("user1").exists()
    assert docker.containers[docker.runs[0]["container_id"]]["running"] is False
    # 空闲回收同时撤销未消费票据
    assert service.browser.consume_bootstrap_ticket(ticket) is None


def test_max_containers_limit_and_availability_degradation(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_max_containers=1,
    )
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    with pytest.raises(ValidationError, match="并发实例已达上限"):
        service.browser.ensure_session(
            "user2", user_name="用户二", agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )
    assert len(docker.runs) == 1

    service.browser._docker = FakeDocker(available=False)
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "Docker 不可用" in availability["reason"]
    with pytest.raises(BackendUnavailable, match="Docker 不可用"):
        service.browser.require_available()

    service.browser._docker = FakeDocker(image_present=False)
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "docker pull" in availability["reason"]
    with pytest.raises(BackendUnavailable, match="docker pull"):
        service.browser.require_available()

    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_enabled=False,
    )
    service.browser._docker = FakeDocker()
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "关闭" in availability["reason"]
    with pytest.raises(ValidationError, match="关闭"):
        service.browser.require_available()


def test_recover_and_stop_all_clean_managed_containers(service, linux_home, wm_paths) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    service.browser.ensure_session(
        "user2", user_name="用户二", agent="pi", scope="personal",
        profile_key=None, target_path="/agent-workspace-pi/",
    )
    assert len(docker.runs) == 2
    # 服务重启 recover 清理全部遗留容器与状态（即使容器仍存活）
    result = service.browser.recover()
    assert result["cleaned"] == 2
    assert result["stopped"] >= 2
    assert service.browser._all_states() == []
    assert all(not info["running"] for info in docker.containers.values())

    # stop_all 在服务退出时回收仍运行的容器
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    stopped = service.browser.stop_all()
    assert stopped["stopped"] >= 1
    assert service.browser._all_states() == []


def _write_identity_config(paths, *, secret: str = "test-sso-secret-0123456789abcdef-0123456789") -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(
        "host = \"127.0.0.1\"\nport = 8765\nadmins = [\"root\"]\n"
        "[identity]\nsso_secret = \"%s\"\nsso_algorithm = \"HS256\"\n"
        "cookie_name = \"agent_bridge_sso\"\ncookie_secure = false\nallow_cli_header = true\n" % secret,
        encoding="utf-8",
    )


def _install_workspace_authorizer(service) -> None:
    prefixes = {
        "dsh": ("/agent-workspace/", "/agent-workspace-shared/"),
        "pi": ("/agent-workspace-pi/", "/agent-workspace-pi-shared/"),
        "dshbot": ("/agent-workspace-dshbot/", "/agent-workspace-dshbot-shared/"),
        "orca": ("/agent-workspace-orca/", "/agent-workspace-orca-shared/"),
    }

    class FakeWorkspaceRuntime:
        def __init__(self, agent: str) -> None:
            self.agent = agent
            self.workspace_url_value = prefixes[agent][0]

        def workspace_url(self, scope: str) -> str:
            return prefixes[self.agent][1 if scope == "shared" else 0]

        def authorize_workspace(self, user_id: str, *, profile_key, scope: str = "personal"):
            url = self.workspace_url(scope)
            return {
                "agent": self.agent,
                "user_id": user_id,
                "scope": scope,
                "group_key": "groupa",
                "linux_user": "linuxgroup",
                "config_dir": "",
                "status": "running",
                "profile_key": profile_key,
                "started_at": "2026-12-22T00:00:00+00:00",
                "last_access_at": "2026-12-22T00:00:00+00:00",
                "idle_minutes": 0,
                "workspace_url": url,
            }

    service.workspace_runtime = lambda agent, mode="web": FakeWorkspaceRuntime(agent)


@pytest.fixture
def browser_app(wm_paths, tmp_path):
    from agent_bridge.api.app import create_app

    _write_identity_config(wm_paths)
    app = create_app(wm_paths, {"root"})
    service = app.state.agent_bridge_service
    home = tmp_path / "linux-home"
    home.mkdir()
    _configure(service, home=home)
    docker = _install_fakes(service, home=home)
    _install_workspace_authorizer(service)
    return app, service, docker, home


def test_browser_api_session_bootstrap_cookie_and_proxy(browser_app) -> None:
    app, service, docker, _home = browser_app
    with TestClient(app, base_url="http://localhost") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        # 未登录拒绝
        assert client.post("/api/v1/agent-workspace/browser/session", json={"agent": "dsh"}).status_code == 401
        # 跨站 POST 拒绝
        cross = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers={**headers, "Origin": "https://evil.example"},
            json={"agent": "dsh"},
        )
        assert cross.status_code == 403

        response = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": None},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["browser_url"] == f"{BROWSER_PROXY_PREFIX}/"
        assert payload["workspace_url"] == "/agent-workspace/"
        assert payload["profile_key"] is None
        assert len(docker.runs) == 1

        chrome_cli = _env_value(docker.runs[0]["args"], "CHROME_CLI")
        assert chrome_cli.startswith(BROWSER_CHROMIUM_STARTUP_FLAGS + " ")
        ticket = parse_qs(urlsplit(_chrome_cli_url(chrome_cli)).query)["ticket"][0]
        bootstrap = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert bootstrap.status_code == 303
        assert bootstrap.headers["location"] == "/agent-workspace/"
        assert bootstrap.headers["referrer-policy"] == "no-referrer"
        cookie_token = bootstrap.cookies.get("agent_bridge_sso")
        assert cookie_token
        claims = jwt.decode(cookie_token, "test-sso-secret-0123456789abcdef-0123456789", algorithms=["HS256"])
        assert claims["user_id"] == "user1"
        assert claims["exp"] > time.time()
        # 一次性票据不能再次使用
        reused = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert reused.status_code == 403
        cookie_headers = {"Cookie": f"agent_bridge_sso={cookie_token}"}

        status = client.get("/api/v1/agent-workspace/browser/status", headers=cookie_headers)
        assert status.status_code == 200
        assert status.json()["status"] == "running"
        assert status.json()["available"] is True

        # HTTP 代理：保持 /agent-browser 前缀、剥离平台 Cookie、注入 Selkies Basic Auth
        state = service.browser._read_state("user1")
        port = state["port"]
        expected_authorization = _basic_auth_header(state["selkies_password"])
        with respx.mock(assert_all_called=False) as mock:
            upstream = mock.get(f"http://127.0.0.1:{port}/agent-browser/assets/app.js").mock(
                return_value=httpx.Response(
                    200,
                    text="selkies-app",
                    headers={"content-type": "application/javascript"},
                )
            )
            proxied = client.get(
                "/agent-browser/assets/app.js",
                headers={**cookie_headers, "Origin": "http://localhost"},
            )
            assert proxied.status_code == 200
            assert proxied.text == "selkies-app"
            sent = upstream.calls.last.request
            assert sent.headers.get("host") == f"127.0.0.1:{port}"
            assert sent.headers.get("origin") == f"http://127.0.0.1:{port}"
            assert "cookie" not in sent.headers
            assert sent.headers.get("authorization") == expected_authorization

            redirect_upstream = mock.get(
                f"http://127.0.0.1:{port}/agent-browser/redirect"
            ).mock(return_value=httpx.Response(302, headers={"location": "/"}))
            redirected = client.get(
                "/agent-browser/redirect", headers=cookie_headers, follow_redirects=False
            )
            assert redirected.status_code == 302
            assert redirected.headers["location"] == "/agent-browser/"
            assert redirect_upstream.called

        # 跨站 Origin 与缺少登录态均拒绝
        assert client.get(
            "/agent-browser/", headers={**cookie_headers, "Origin": "https://evil.example"}
        ).status_code == 403
        client.cookies.clear()
        assert client.get("/agent-browser/").status_code == 401

        # 停止后代理返回明确的“未运行”提示
        stopped = client.post("/api/v1/agent-workspace/browser/stop", headers=cookie_headers)
        assert stopped.status_code == 200
        assert stopped.json()["stopped"] is True
        gone = client.get("/agent-browser/", headers=cookie_headers)
        assert gone.status_code == 409
        assert "远程浏览器未运行" in gone.text

        # 服务退出 stop_all 清理（容器已在停止接口移除）
        assert all(not info["running"] for info in docker.containers.values())


def test_browser_api_accepts_orca_and_bootstraps_orca_workspace(browser_app) -> None:
    app, service, docker, _home = browser_app
    with TestClient(app, base_url="http://localhost") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        response = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "orca", "scope": "personal", "profile_key": "profile-a"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["agent"] == "orca"
        assert payload["workspace_url"] == "/agent-workspace-orca/"
        assert payload["profile_key"] == "profile-a"
        assert len(docker.runs) == 1
        chrome_cli = _env_value(docker.runs[0]["args"], "CHROME_CLI")
        assert BROWSER_CHROMIUM_STARTUP_FLAGS in chrome_cli
        ticket = parse_qs(urlsplit(_chrome_cli_url(chrome_cli)).query)["ticket"][0]
        bootstrap = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert bootstrap.status_code == 303
        assert bootstrap.headers["location"] == "/agent-workspace-orca/"

        shared = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "orca", "scope": "shared", "profile_key": None},
        )
        assert shared.status_code == 200, shared.text
        assert shared.json()["workspace_url"] == "/agent-workspace-orca-shared/"
        assert shared.json()["agent"] == "orca"
        # 仅范围变化：复用容器并通过容器内 Chromium 打开新目标的引导 URL
        assert len(docker.runs) == 1
        assert len(docker.open_url_calls) == 1
        assert docker.consumed_tickets[-1]["next_path"] == "/agent-workspace-orca-shared/"
        assert shared.json()["target_path"] == "/agent-workspace-orca-shared/"


def test_browser_api_accepts_non_loopback_http_local_and_proxy_https(browser_app) -> None:
    """HTTP 非回环地址也能创建会话（Selkies 预检由代理改写回落 jpeg），不再要求安全上下文。"""
    app, _service, docker, _home = browser_app
    headers = {"X-Agent-Bridge-User": "user1"}
    with TestClient(app, base_url="http://10.0.0.222:18080") as client:
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "orca", "scope": "personal", "profile_key": None},
        )
        assert created.status_code == 200, created.text
        assert created.json()["browser_url"] == f"{BROWSER_PROXY_PREFIX}/"
        assert len(docker.runs) == 1
        proxied = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers={**headers, "X-Forwarded-Proto": "https"},
            json={"agent": "orca", "scope": "personal", "profile_key": None},
        )
        assert proxied.status_code == 200, proxied.text
    with TestClient(app, base_url="http://127.0.0.1:18080") as client:
        local = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal"},
        )
        assert local.status_code == 200, local.text
    with TestClient(app, base_url="https://10.0.0.222:18443") as client:
        secure = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "pi", "scope": "personal"},
        )
        assert secure.status_code == 200, secure.text


def test_browser_proxy_accepts_https_origin_behind_tls_reverse_proxy(browser_app) -> None:
    """HTTPS 反代（uvicorn 信任代理头后 scope.scheme=https）下 HTTPS Origin 应通过，HTTP Origin 拒绝。"""
    app, service, _docker, _home = browser_app
    with TestClient(app, base_url="https://testserver") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "pi", "scope": "personal"},
        )
        assert created.status_code == 200, created.text
        state = service.browser._read_state("user1")
        port = state["port"]
        with respx.mock(assert_all_called=False) as mock:
            upstream = mock.get(f"http://127.0.0.1:{port}/agent-browser/").mock(
                return_value=httpx.Response(200, text="selkies-https")
            )
            ok = client.get(
                "/agent-browser/", headers={**headers, "Origin": "https://testserver"}
            )
            assert ok.status_code == 200, ok.text
            assert ok.text == "selkies-https"
            assert upstream.calls.last.request.headers.get("origin") == f"http://127.0.0.1:{port}"
            rejected = client.get(
                "/agent-browser/", headers={**headers, "Origin": "http://testserver"}
            )
            assert rejected.status_code == 403
        # TestClient 的 WebSocket 恒用 ws scheme，无法模拟反代后的 wss；直接覆盖 helper。
        from agent_bridge.api.routes.workspace_browser import browser_ws_origin_allowed

        assert browser_ws_origin_allowed("wss", "https://testserver", "testserver")
        assert not browser_ws_origin_allowed("wss", "http://testserver", "testserver")
        assert browser_ws_origin_allowed("ws", "http://testserver", "testserver")
        assert not browser_ws_origin_allowed("ws", "https://evil.example", "testserver")


def test_browser_api_degrades_when_docker_unavailable(browser_app) -> None:
    app, service, _docker, _home = browser_app
    service.browser._docker = FakeDocker(available=False)
    service.browser._clear_availability_cache()
    with TestClient(app, base_url="http://localhost") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        catalog = client.get("/api/v1/agent-workspace/agents", headers=headers)
        assert catalog.status_code == 200
        agents = catalog.json()["agents"]
        assert all(item["supports_browser"] is True for item in agents)
        assert all(item["browser_available"] is False for item in agents)
        assert "Docker 不可用" in agents[0]["browser_unavailable_reason"]
        session = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh"},
        )
        assert session.status_code == 503
        assert "Docker 不可用" in session.json()["detail"]


class _EchoWebSocketServer:
    def __init__(self) -> None:
        self.port = 0
        self.headers: dict[str, str] = {}
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        from websockets.asyncio.server import serve

        async def _run() -> None:
            async def handler(connection) -> None:
                header_map = getattr(getattr(connection, "request", None), "headers", None)
                if header_map is not None:
                    self.headers = {
                        "authorization": str(header_map.get("authorization", "")),
                    }
                async for message in connection:
                    await connection.send(message)

            async with serve(handler, "127.0.0.1", 0, max_size=None) as server:
                self.port = server.sockets[0].getsockname()[1]
                self._ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.05)

        self._thread = threading.Thread(target=asyncio.run, args=(_run(),), daemon=True)
        self._thread.start()
        assert self._ready.wait(_THREAD_WAIT_TIMEOUT), "echo websocket server did not start"

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=_THREAD_WAIT_TIMEOUT)


def test_browser_websocket_proxy_relays_large_binary_frames_and_checks_origin(browser_app) -> None:
    app, service, docker, _home = browser_app
    server = _EchoWebSocketServer()
    server.start()
    try:
        with TestClient(app, base_url="http://localhost") as client:
            headers = {"X-Agent-Bridge-User": "user1"}
            created = client.post(
                "/api/v1/agent-workspace/browser/session",
                headers=headers,
                json={"agent": "pi", "scope": "personal"},
            )
            assert created.status_code == 200, created.text
            # 把已登记端口指向 echo 上游，验证真实 WS 泵
            state = service.browser._read_state("user1")
            state["port"] = server.port
            service.browser._write_state("user1", state)

            # 跨站 Origin 在连接上游前直接关闭
            with pytest.raises(WebSocketDisconnect) as cross_error:
                with client.websocket_connect(
                    "/agent-browser/api/websockets",
                    headers={**headers, "Origin": "https://evil.example"},
                ):
                    pass
            assert cross_error.value.code == 1008
            with pytest.raises(WebSocketDisconnect) as missing_error:
                with client.websocket_connect(
                    "/agent-browser/api/websockets",
                    headers={"Origin": "http://testserver"},
                ):
                    pass
            assert missing_error.value.code == 1008

            with client.websocket_connect(
                "/agent-browser/api/websockets",
                headers={**headers, "Origin": "http://testserver"},
            ) as socket:
                socket.send_text("selkies-hello")
                assert socket.receive_text() == "selkies-hello"
                socket.send_bytes(b"\x01\x02\x03")
                assert socket.receive_bytes() == b"\x01\x02\x03"
                large = b"x" * (2 * 1024 * 1024)
                socket.send_bytes(large)
                assert socket.receive_bytes() == large
            state = service.browser._read_state("user1")
            assert server.headers.get("authorization") == _basic_auth_header(state["selkies_password"])
            # 连接期间端口目标保持不变；断开不影响容器状态
            assert service.browser._read_state("user1") is not None
    finally:
        server.stop()


def test_browser_config_api_round_trip_and_validation(browser_app) -> None:
    app, _service, _docker, _home = browser_app
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        path = "/api/v1/agent-workspace/runtime-config"
        current = client.get(path, headers=headers).json()
        assert current["browser_enabled"] is True
        assert current["browser_idle_timeout_minutes"] == 30
        assert current["browser_max_containers"] == 10
        saved = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "browser_enabled": True,
                "browser_image": "lscr.io/linuxserver/chromium:version-4e17f678",
                "browser_idle_timeout_minutes": 20,
                "browser_max_containers": 4,
                "browser_memory_mb": 1536,
                "browser_cpus": 3,
                "browser_internal_base_url": "http://host.docker.internal:8765",
                "expected_edit_token": current["edit_token"],
            },
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["browser_image"] == "lscr.io/linuxserver/chromium:version-4e17f678"
        assert body["browser_idle_timeout_minutes"] == 20
        assert body["browser_max_containers"] == 4
        assert body["browser_memory_mb"] == 1536
        assert body["browser_cpus"] == 3
        assert body["browser_internal_base_url"] == "http://host.docker.internal:8765"
        # 旧客户端不携带 browser 字段时保留已保存值
        current = client.get(path, headers=headers).json()
        legacy = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "expected_edit_token": current["edit_token"],
            },
        )
        assert legacy.status_code == 200, legacy.text
        assert legacy.json()["browser_idle_timeout_minutes"] == 20

        for invalid in (
            {"browser_image": "-rm"},
            {"browser_idle_timeout_minutes": 0},
            {"browser_max_containers": 51},
            {"browser_memory_mb": 128},
            {"browser_memory_mb": 1536.5},
            {"browser_memory_mb": 65537},
            {"browser_cpus": 0},
            {"browser_cpus": 1.5},
            {"browser_cpus": 65},
            {"browser_internal_base_url": "ftp://example.com"},
        ):
            current = client.get(path, headers=headers).json()
            rejected = client.put(
                path,
                headers=headers,
                json={
                    "web_command": current["web_command"],
                    "idle_timeout_minutes": current["idle_timeout_minutes"],
                    "base_url": current["base_url"],
                    "available_models": current["available_models"],
                    "expected_edit_token": current["edit_token"],
                    **invalid,
                },
            )
            assert rejected.status_code in {400, 422}, (invalid, rejected.status_code, rejected.text)


def test_bootstrap_checks_sso_secret_before_consuming_ticket(wm_paths) -> None:
    from agent_bridge.api.app import create_app

    _write_identity_config(wm_paths, secret="")
    app = create_app(wm_paths, {"root"})
    service = app.state.agent_bridge_service
    ticket = service.browser.issue_bootstrap_ticket(
        user_id="user1", user_name="用户一", next_path="/agent-workspace/",
    )
    with TestClient(app) as client:
        response = client.get(
            f"{BROWSER_BOOTSTRAP_PATH}?ticket={ticket}", follow_redirects=False
        )
        assert response.status_code == 503
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "SSO 密钥" in response.text
        # 未配置密钥时票据不应被提前消费（仍在 lifespan 内，stop_all 尚未撤销）
        assert service.browser.consume_bootstrap_ticket(ticket) is not None


def test_sanitize_browser_text_hides_ticket() -> None:
    raw = "open http://host/agent-browser/bootstrap?ticket=secret-token&x=1 failed"
    cleaned = sanitize_browser_text(raw)
    assert "secret-token" not in cleaned
    assert "ticket=***" in cleaned


def _completed(args, *, rc: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args, rc, stdout, stderr)


def test_cli_runtime_detects_runtime_kind_and_caches() -> None:
    calls: list[list[str]] = []

    def podman_docker_handler(args, *, timeout=None):
        calls.append(list(args))
        if args == ["version"]:
            return _completed(args, stdout="Client: Podman Engine\nVersion: 5.2.0\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="docker")
    runtime._run = podman_docker_handler
    # podman-docker 提供的 docker 兼容命令：通过版本输出识别为 Podman 并缓存
    assert runtime.runtime_kind() == "podman"
    assert runtime.runtime_kind() == "podman"
    assert calls == [["version"]]

    # bin 名称直接含 podman 时无需子进程检测
    named = DockerCliBrowserRuntime(docker_bin="/usr/bin/podman")
    named._run = lambda args, *, timeout=None: pytest.fail("不应执行子进程检测")
    assert named.runtime_kind() == "podman"

    docker_calls: list[list[str]] = []

    def docker_handler(args, *, timeout=None):
        docker_calls.append(list(args))
        if args == ["version"]:
            return _completed(args, stdout="Client: Docker Engine\nVersion: 29.8.2\n")
        if args == ["version", "--format", "{{.Server.Version}}"]:
            return _completed(args, stdout="29.8.2\n")
        raise AssertionError(args)

    docker = DockerCliBrowserRuntime(docker_bin="docker")
    docker._run = docker_handler
    kind = docker.runtime_kind()
    status = docker.status()
    assert kind == "docker"
    assert docker_calls.count(["version"]) == 1
    assert status["available"] is True
    assert status["runtime"] == "docker"
    assert status["network_isolation"] == "icc_disabled"
    assert status["version"] == "29.8.2"


def test_podman_remove_stops_with_grace_then_rm_force() -> None:
    calls: list[tuple[list[str], float | None]] = []

    def handler(args, *, timeout=None):
        calls.append((list(args), timeout))
        if args[:2] == ["stop", "-t"]:
            assert args == ["stop", "-t", str(PODMAN_STOP_GRACE_SECONDS), "ref-1"]
            return _completed(args)
        if args[:2] == ["rm", "-f"]:
            return _completed(args)
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    assert runtime.remove("ref-1") is True
    assert [args for args, _ in calls] == [
        ["stop", "-t", str(PODMAN_STOP_GRACE_SECONDS), "ref-1"],
        ["rm", "-f", "ref-1"],
    ]


def test_podman_remove_continues_after_stop_failure_and_is_idempotent() -> None:
    calls: list[list[str]] = []

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args[0] == "stop":
            return _completed(args, rc=125, stderr="Error: unexpected stop failure")
        if args[0] == "rm":
            return _completed(args, stdout="ref-2\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    assert runtime.remove("ref-2") is True
    assert calls == [
        ["stop", "-t", str(PODMAN_STOP_GRACE_SECONDS), "ref-2"],
        ["rm", "-f", "ref-2"],
    ]

    def missing_handler(args, *, timeout=None):
        if args[0] == "stop":
            return _completed(args, rc=125, stderr="Error: no such container ref-3")
        return _completed(args, rc=125, stderr="Error: no container with name or ID ref-3 found")

    missing = DockerCliBrowserRuntime(docker_bin="podman")
    missing._run = missing_handler
    assert missing.remove("ref-3") is True

    def timed_out(args, *, timeout=None):
        if args[0] == "stop":
            raise subprocess.TimeoutExpired(args, timeout or 0)
        return _completed(args, stdout="ref-4\n")

    timeout_runtime = DockerCliBrowserRuntime(docker_bin="podman")
    timeout_runtime._run = timed_out
    assert timeout_runtime.remove("ref-4") is True

    def failed_rm(args, *, timeout=None):
        if args[0] == "stop":
            return _completed(args)
        return _completed(args, rc=125, stderr="Error: container is stopping")

    failing = DockerCliBrowserRuntime(docker_bin="podman")
    failing._run = failed_rm
    assert failing.remove("ref-5") is False


def test_docker_remove_keeps_single_rm_force_call() -> None:
    calls: list[list[str]] = []

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args == ["version"]:
            return _completed(args, stdout="Docker version 29.8.2, build abc\n")
        if args[:2] == ["rm", "-f"]:
            return _completed(args)
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="docker")
    runtime._run = handler
    assert runtime.remove("docker-ref") is True
    assert calls == [["version"], ["rm", "-f", "docker-ref"]]


def test_cli_open_url_execs_wrapped_chromium_as_user_with_container_env(caplog) -> None:
    calls: list[tuple[list[str], float | None]] = []

    def handler(args, *, timeout=None):
        calls.append((list(args), timeout))
        return _completed(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    url = "http://host.docker.internal:8765/agent-browser/bootstrap?ticket=secret-token"
    assert runtime.open_url("cid-1", url, uid=2001, gid=2002) is True
    args, timeout = calls[0]
    assert args == [
        "exec", "-d",
        "-u", "2001:2002",
        "cid-1",
        BROWSER_CONTAINER_ENV_WRAPPER,
        BROWSER_CHROMIUM_WRAPPER,
        *BROWSER_CHROMIUM_STARTUP_FLAGS.split(),
        f"{BROWSER_CHROMIUM_APP_FLAG}{url}",
    ]
    assert timeout is not None

    # https 模式下若 Chromium 需要重新启动，同样传入证书 SPKI 放行参数
    calls.clear()
    assert runtime.open_url(
        "cid-1", url, uid=2001, gid=2002, chrome_spki="spki-value"
    ) is True
    assert calls[0][0][-2] == f"{CHROME_SPKI_FLAG}=spki-value"

    def failing(args, *, timeout=None):
        return _completed(args, rc=125, stderr=f"Error: failed for {url}")

    failing_runtime = DockerCliBrowserRuntime(docker_bin="docker")
    failing_runtime._run = failing
    with caplog.at_level(logging.WARNING, logger="agent_bridge.agent_workspace.browser_service"):
        assert failing_runtime.open_url("cid-1", url, uid=2001, gid=2002) is False
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "ticket=***" in messages
    assert "secret-token" not in messages

    def timed_out(args, *, timeout=None):
        raise subprocess.TimeoutExpired(args, timeout or 0)

    timeout_runtime = DockerCliBrowserRuntime(docker_bin="podman")
    timeout_runtime._run = timed_out
    assert timeout_runtime.open_url("cid-1", url, uid=2001, gid=2002) is False


def test_stop_user_session_marks_stopping_and_suppresses_runtime_autostart(
    browser_app, monkeypatch
) -> None:
    app, service, docker, _home = browser_app
    with TestClient(app, base_url="http://localhost") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal"},
        )
        assert created.status_code == 200, created.text
        entered = threading.Event()
        release = threading.Event()
        original_remove = docker.remove

        def blocking_remove(ref: str) -> bool:
            entered.set()
            assert release.wait(_THREAD_WAIT_TIMEOUT), "测试未释放 remove"
            return original_remove(ref)

        monkeypatch.setattr(docker, "remove", blocking_remove)
        result: dict = {}

        def run_stop():
            result["payload"] = service.browser.stop_user_session("user1")

        thread = _start_daemon_thread(run_stop, name="browser-stop-session")
        try:
            assert entered.wait(_THREAD_WAIT_TIMEOUT)
            assert service.browser.is_stopping("user1") is True

            # 工作台代理在远程浏览器停止窗口内不得按需启动 runtime。
            from agent_bridge.api.workspace_proxy import AgentWorkspaceProxyMiddleware
            from agent_bridge.access_control.identity import IdentityConfig, RequestIdentityResolver

            ensure_calls: list[str] = []

            class FakeRuntime:
                def require_runtime_target(self, user_id: str, *, scope: str = "personal"):
                    return None

                def ensure_running(self, user_id: str, **kwargs):
                    ensure_calls.append(user_id)
                    return {"status": "running"}

            class FakeService:
                browser = service.browser

                def workspace_runtime(self, agent: str, *, mode: str = "web"):
                    return FakeRuntime()

            middleware = AgentWorkspaceProxyMiddleware(
                app=lambda *args: None,
                service=FakeService(),
                identity_resolver=RequestIdentityResolver(IdentityConfig()),
            )
            scope = {
                "type": "http",
                "method": "GET",
                "path": "/agent-workspace/",
                "query_string": b"",
                "headers": [
                    (b"x-agent-bridge-user", b"user1"),
                    (b"user-agent", b"Mozilla/5.0 AgentBridgeClient/1.0"),
                ],
            }
            sent: list[dict] = []

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message):
                sent.append(message)

            asyncio.run(middleware(scope, receive, send))
            assert ensure_calls == []
            assert any(msg.get("status") == 404 for msg in sent if msg["type"] == "http.response.start")
        finally:
            release.set()
            _join_daemon_threads([thread])
        assert result["payload"] == {"user_id": "user1", "stopped": True}
        assert service.browser.is_stopping("user1") is False
        assert docker.runs


def test_stop_user_session_failure_keeps_short_autostart_cooldown(browser_app, monkeypatch) -> None:
    app, service, docker, _home = browser_app
    with TestClient(app, base_url="http://localhost") as client:
        headers = {"X-Agent-Bridge-User": "user1"}
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "pi", "scope": "personal"},
        )
        assert created.status_code == 200, created.text
        monkeypatch.setattr(docker, "remove", lambda ref: False)
        stopped = service.browser.stop_user_session("user1")
        assert stopped["stopped"] is False
        assert service.browser.is_stopping("user1") is True
        service.browser._autostart_suppressed_until["user1"] = time.monotonic() - 1
        assert service.browser.is_stopping("user1") is False


def test_podman_status_version_fallbacks_and_unavailable() -> None:
    calls: list[list[str]] = []

    def server_missing_handler(args, *, timeout=None):
        calls.append(list(args))
        if args == ["version", "--format", "{{.Client.Version}}"]:
            return _completed(args, rc=125, stderr="template: client unavailable")
        if args == ["version", "--format", "{{.Server.Version}}"]:
            return _completed(args, stdout="<no value>\n")
        if args == ["--version"]:
            return _completed(args, stdout="podman version 5.2.0\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = server_missing_handler
    status = runtime.status()
    assert status == {
        "available": True,
        "runtime": "podman",
        "network_isolation": "basic_auth_only",
        "version": "5.2.0",
        "message": "本地 Podman 运行时已就绪",
    }
    assert calls == [
        ["version", "--format", "{{.Client.Version}}"],
        ["version", "--format", "{{.Server.Version}}"],
        ["--version"],
    ]

    client_calls: list[list[str]] = []

    def client_handler(args, *, timeout=None):
        client_calls.append(list(args))
        if args == ["version", "--format", "{{.Client.Version}}"]:
            return _completed(args, stdout="4.9.3\n")
        raise AssertionError(args)

    client_runtime = DockerCliBrowserRuntime(docker_bin="podman")
    client_runtime._run = client_handler
    status = client_runtime.status()
    assert status["available"] is True
    assert status["version"] == "4.9.3"
    assert client_calls == [["version", "--format", "{{.Client.Version}}"]]

    missing = DockerCliBrowserRuntime(docker_bin="podman")
    missing._run = lambda args, *, timeout=None: (_ for _ in ()).throw(FileNotFoundError("podman"))
    unavailable = missing.status()
    assert unavailable["available"] is False
    assert unavailable["runtime"] == "podman"
    assert unavailable["network_isolation"] == "basic_auth_only"
    assert "Podman 不可用" in unavailable["message"]

    def failing_handler(args, *, timeout=None):
        return _completed(args, rc=125, stderr="Error: cannot connect to runtime\n")

    failing = DockerCliBrowserRuntime(docker_bin="podman")
    failing._run = failing_handler
    failed = failing.status()
    assert failed["available"] is False
    assert "cannot connect to runtime" in failed["message"]


def test_podman_ensure_network_skips_enable_icc_and_reuses(caplog) -> None:
    calls: list[list[str]] = []
    exists = {"value": False}

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args[:2] == ["network", "inspect"]:
            if exists["value"]:
                return _completed(args, stdout='[{"name":"net1"}]\n')
            return _completed(args, rc=125, stderr="Error: network net1 not found\n")
        if args[:2] == ["network", "create"]:
            exists["value"] = True
            return _completed(args, stdout="net1\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    with caplog.at_level(logging.WARNING, logger="agent_bridge.agent_workspace.browser_service"):
        runtime.ensure_network("net1", labels={"com.agent-bridge.managed": "true"})
        runtime.ensure_network("net1", labels={"com.agent-bridge.managed": "true"})
    create_calls = [call for call in calls if call[:2] == ["network", "create"]]
    assert create_calls == [[
        "network",
        "create",
        "--driver",
        "bridge",
        "--label",
        "com.agent-bridge.managed=true",
        "net1",
    ]]
    assert all("enable_icc" not in " ".join(call) for call in calls)
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "Podman" in warnings[0] and "enable_icc" in warnings[0] and "Basic Auth" in warnings[0]


def test_podman_ensure_network_rechecks_concurrent_create_and_errors() -> None:
    inspect_count = {"value": 0}

    def concurrent_handler(args, *, timeout=None):
        if args[:2] == ["network", "inspect"]:
            inspect_count["value"] += 1
            if inspect_count["value"] >= 2:
                return _completed(args, stdout="[]\n")
            return _completed(args, rc=125, stderr="network not found")
        if args[:2] == ["network", "create"]:
            return _completed(args, rc=125, stderr="Error: network with name net1 already exists\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = concurrent_handler
    runtime.ensure_network("net1")
    assert inspect_count["value"] == 2

    def failed_create_handler(args, *, timeout=None):
        if args[:2] == ["network", "inspect"]:
            return _completed(args, rc=125, stderr="network not found")
        if args[:2] == ["network", "create"]:
            return _completed(args, rc=125, stderr="Error: permission denied\n")
        raise AssertionError(args)

    failing = DockerCliBrowserRuntime(docker_bin="podman")
    failing._run = failed_create_handler
    with pytest.raises(BrowserContainerError, match="创建远程浏览器隔离网络失败：Error: permission denied"):
        failing.ensure_network("net1")

    def inspect_error_handler(args, *, timeout=None):
        raise FileNotFoundError("podman missing")

    broken = DockerCliBrowserRuntime(docker_bin="podman")
    broken._run = inspect_error_handler
    with pytest.raises(BrowserContainerError, match="检查远程浏览器隔离网络失败"):
        broken.ensure_network("net1")


def test_docker_ensure_network_keeps_enable_icc_contract() -> None:
    calls: list[list[str]] = []
    mode = {"state": "false", "concurrent_inspects": 0}
    expected_inspect = [
        "network",
        "inspect",
        "-f",
        '{{index .Options "com.docker.network.bridge.enable_icc"}}',
        "netd",
    ]

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args == ["version"]:
            return _completed(args, stdout="Docker version 29.8.2, build abc\n")
        if args[:2] == ["network", "inspect"]:
            assert args == expected_inspect
            if mode["state"] == "true":
                return _completed(args, stdout="true\n")
            if mode["state"] == "missing":
                return _completed(args, rc=1, stderr="Error: No such network: netd\n")
            if mode["state"] == "concurrent":
                mode["concurrent_inspects"] += 1
                if mode["concurrent_inspects"] == 1:
                    return _completed(args, rc=1, stderr="Error: No such network: netd\n")
            return _completed(args, stdout="false\n")
        if args[:2] == ["network", "create"]:
            if mode["state"] == "concurrent":
                return _completed(args, rc=1, stderr="Error: network with name netd already exists\n")
            return _completed(args, stdout="id\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="docker")
    runtime._run = handler
    runtime.ensure_network("netd")
    assert all(call[:2] != ["network", "create"] for call in calls)

    mode["state"] = "true"
    with pytest.raises(BrowserContainerError, match="未关闭容器间通信"):
        runtime.ensure_network("netd")

    calls.clear()
    mode["state"] = "missing"
    runtime.ensure_network("netd", labels={"k": "v"})
    assert [call for call in calls if call[:2] == ["network", "create"]] == [[
        "network",
        "create",
        "--driver",
        "bridge",
        "--opt",
        "com.docker.network.bridge.enable_icc=false",
        "--label",
        "k=v",
        "netd",
    ]]

    calls.clear()
    mode["state"] = "concurrent"
    runtime.ensure_network("netd")
    assert len([call for call in calls if call[:2] == ["network", "create"]]) == 1


def test_cli_runtime_podman_lifecycle_commands() -> None:
    calls: list[list[str]] = []

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args[:2] == ["stop", "-t"]:
            ref = args[3]
            if ref == "gone":
                return _completed(
                    args,
                    rc=125,
                    stderr='Error: no container with name or ID "gone" found: no such container\n',
                )
            return _completed(args)
        if args[:2] == ["rm", "-f"]:
            if args[2] == "gone":
                return _completed(
                    args,
                    rc=125,
                    stderr='Error: no container with name or ID "gone" found: no such container\n',
                )
            if args[2] == "obj":
                return _completed(args, rc=125, stderr="Error: no such object: obj\n")
            if args[2] == "denied":
                return _completed(args, rc=125, stderr="Error: permission denied\n")
            return _completed(args, stdout="ok\n")
        if args[:3] == ["inspect", "-f", "{{.State.Running}}"]:
            return _completed(args, stdout="true\n")
        if args[:2] == ["ps", "-aq"]:
            return _completed(args, stdout="cid-a\ncid-b\n")
        if args[:2] == ["logs", "--tail"]:
            return _completed(args, stdout="ready ticket=secret&x=1\n", stderr="warn\n")
        if args[:2] == ["run", "-d"]:
            if args[-1] == "fail-image":
                return _completed(args, rc=125, stderr="Error: image not found\n")
            return _completed(args, stdout="podcid123\n", stderr="WARN[0000] test\n")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    assert runtime.remove("gone") is True
    assert runtime.remove("obj") is True
    assert runtime.remove("denied") is False
    assert runtime.remove("cid-live") is True
    assert runtime.inspect_running("cid-live") is True
    assert runtime.list_ids({"com.agent-bridge.browser.root": "x"}) == ["cid-a", "cid-b"]
    ps_call = next(call for call in calls if call[:2] == ["ps", "-aq"])
    assert ps_call == ["ps", "-aq", "--filter", "label=com.agent-bridge.browser.root=x"]
    logs = runtime.logs("cid-live", lines=10)
    assert "ticket=***" in logs and "secret" not in logs
    assert runtime.run_detached(["--name", "c", "img"]) == "podcid123"
    with pytest.raises(BrowserContainerError, match="image not found"):
        runtime.run_detached(["--name", "c", "fail-image"])

    def empty_id_handler(args, *, timeout=None):
        if args[:2] == ["run", "-d"]:
            return _completed(args, stdout="")
        raise AssertionError(args)

    empty = DockerCliBrowserRuntime(docker_bin="podman")
    empty._run = empty_id_handler
    with pytest.raises(BrowserContainerError, match="podman run 未返回容器 ID"):
        empty.run_detached(["--name", "c", "img"])


def test_service_starts_and_stops_podman_container_via_cli(service, linux_home, caplog) -> None:
    _configure(service, home=linux_home)
    calls: list[list[str]] = []
    networks: set[str] = set()
    containers: dict[str, dict] = {}
    next_id = {"value": 0}

    def handler(args, *, timeout=None):
        calls.append(list(args))
        if args == ["version"]:
            return _completed(args, stdout="Client: Podman Engine\n")
        if args[:2] == ["version", "--format"]:
            return _completed(args, stdout="5.2.0\n")
        if args[:2] == ["image", "inspect"]:
            return _completed(args, stdout="[]\n")
        if args[:2] == ["network", "inspect"]:
            name = args[2]
            return _completed(args, rc=0 if name in networks else 125, stderr="" if name in networks else "not found")
        if args[:2] == ["network", "create"]:
            networks.add(args[-1])
            return _completed(args, stdout=args[-1] + "\n")
        if args[:2] == ["run", "-d"]:
            next_id["value"] += 1
            cid = f"podcid-{next_id['value']}"
            containers[cid] = {"name": _arg_after(args[2:], "--name"), "running": True}
            return _completed(args, stdout=cid + "\n")
        if args[:3] == ["inspect", "-f", "{{.State.Running}}"]:
            ref = args[3]
            for cid, info in containers.items():
                if ref in {cid, info["name"]}:
                    return _completed(args, stdout="true\n" if info["running"] else "false\n")
            return _completed(args, rc=1, stderr="no such container")
        if args[:2] == ["stop", "-t"]:
            ref = args[3]
            for cid, info in containers.items():
                if ref in {cid, info["name"]}:
                    info["running"] = False
            return _completed(args)
        if args[:2] == ["rm", "-f"]:
            ref = args[2]
            for cid, info in containers.items():
                if ref in {cid, info["name"]}:
                    info["running"] = False
            return _completed(args)
        if args[:3] == ["logs", "--tail", "30"]:
            return _completed(args, stdout="ready\n")
        if args[:2] == ["ps", "-aq"]:
            return _completed(args, stdout="")
        raise AssertionError(args)

    runtime = DockerCliBrowserRuntime(docker_bin="podman")
    runtime._run = handler
    service.browser._docker = runtime
    service.browser._passwd_lookup = _make_passwd_lookup(linux_home)
    service.browser._probe_http = lambda port, state=None: True
    service.browser._clear_availability_cache()
    with caplog.at_level(logging.WARNING, logger="agent_bridge.agent_workspace.browser_service"):
        availability = service.browser.availability()
        assert availability["available"] is True
        assert availability["docker"]["runtime"] == "podman"
        assert availability["docker"]["network_isolation"] == "basic_auth_only"
        session = service.browser.ensure_session(
            "user1",
            user_name="用户一",
            agent="dsh",
            scope="personal",
            profile_key=None,
            target_path="/agent-workspace/",
        )
    assert session["status"] == "running"
    create_calls = [call for call in calls if call[:2] == ["network", "create"]]
    assert len(create_calls) == 1
    assert "--driver" in create_calls[0] and "bridge" in create_calls[0]
    assert "enable_icc" not in " ".join(create_calls[0])
    run_call = next(call for call in calls if call[:2] == ["run", "-d"])
    assert "--shm-size" in run_call and "--pids-limit" in run_call
    assert "--network" in run_call and "-p" in run_call
    assert "--privileged" not in run_call
    state = service.browser._read_state("user1")
    assert state["container_runtime"] == "podman"
    assert service.browser.stop_user_session("user1")["stopped"] is True
    assert any(call[:2] == ["rm", "-f"] for call in calls)
    assert any(
        record.levelno == logging.WARNING and "Podman" in record.getMessage()
        for record in caplog.records
    )


def test_availability_podman_pull_hint(service, linux_home) -> None:
    _configure(service, home=linux_home)
    _install_fakes(service, home=linux_home, docker=FakeDocker(image_present=False, runtime="podman"))
    availability = service.browser.availability()
    assert availability["available"] is False
    assert "podman pull" in availability["reason"]


def test_browser_internal_base_url_follows_https_server_mode(
    service, wm_paths, self_signed_cert
) -> None:
    cert, key = self_signed_cert
    wm_paths.config_dir.mkdir(parents=True, exist_ok=True)
    wm_paths.server_config_path.write_text(
        'host = "0.0.0.0"\nport = 8765\nadmins = ["root"]\n'
        'mode = "https"\n'
        f'ssl_certfile = "{cert}"\nssl_keyfile = "{key}"\n',
        encoding="utf-8",
    )
    # 未显式配置 browser_internal_base_url 时，按 server.toml 的监听模式推导 scheme。
    assert service.browser._internal_base_url({"internal_base_url": ""}) == "https://host.docker.internal:8765"
    assert service.browser.session_cookie_secure() is True
    # 显式配置仍优先，可覆盖为反代/内部地址。
    assert (
        service.browser._internal_base_url({"internal_base_url": "http://bridge.internal:9000/"})
        == "http://bridge.internal:9000"
    )


def _write_https_server_config(paths, cert: Path, key: Path) -> None:
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    paths.server_config_path.write_text(
        'host = "0.0.0.0"\nport = 8765\nadmins = ["root"]\n'
        'mode = "https"\n'
        f'ssl_certfile = "{cert}"\nssl_keyfile = "{key}"\n',
        encoding="utf-8",
    )


def _clear_explicit_browser_internal_base(service) -> None:
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="",
    )


def _generate_ec_cert_pair(cert_path: Path, key_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rotated.localhost")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)


def _expected_spki_fingerprint(cert_path: Path) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    spki_der = cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")


def test_certificate_spki_sha256_base64_uses_leaf_and_handles_failures(
    tmp_path: Path, self_signed_cert, caplog
) -> None:
    cert, _key = self_signed_cert
    expected = _expected_spki_fingerprint(cert)
    assert certificate_spki_sha256_base64(cert) == expected
    assert len(base64.b64decode(expected)) == 32

    # 链式证书取第一张叶子证书；吊牌顺序变化会影响结果，证明非取末尾。
    second_cert = tmp_path / "second.pem"
    second_key = tmp_path / "second.key"
    _generate_ec_cert_pair(second_cert, second_key)
    second_expected = _expected_spki_fingerprint(second_cert)
    assert second_expected != expected
    chained = tmp_path / "chain.pem"
    chained.write_bytes(cert.read_bytes() + b"\n" + second_cert.read_bytes())
    assert certificate_spki_sha256_base64(chained) == expected

    # 同一路径证书文件变化后重新计算，不复用旧缓存。
    rotate = tmp_path / "rotate.pem"
    rotate.write_bytes(cert.read_bytes())
    assert certificate_spki_sha256_base64(rotate) == expected
    rotate.write_bytes(second_cert.read_bytes())
    assert certificate_spki_sha256_base64(rotate) == second_expected

    with caplog.at_level(logging.WARNING, logger="agent_bridge.agent_workspace.browser_service"):
        broken = tmp_path / "broken.pem"
        broken.write_text("not a certificate", encoding="utf-8")
        assert certificate_spki_sha256_base64(broken) is None
        assert certificate_spki_sha256_base64(tmp_path / "missing.pem") is None
    assert any("SPKI" in record.getMessage() for record in caplog.records)


def test_https_mode_chrome_cli_scopes_spki_and_rebuilds_on_cert_rotation(
    service, linux_home, wm_paths, self_signed_cert
) -> None:
    _configure(service, home=linux_home)
    cert, key = self_signed_cert
    _write_https_server_config(wm_paths, cert, key)
    _clear_explicit_browser_internal_base(service)
    docker = _install_fakes(service, home=linux_home)

    first = service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert first["status"] == "running"
    assert len(docker.runs) == 1
    args = docker.runs[0]["args"]
    expected = _expected_spki_fingerprint(cert)
    chrome_cli = _env_value(args, "CHROME_CLI")
    parts = chrome_cli.split(" ")
    startup_flags = BROWSER_CHROMIUM_STARTUP_FLAGS.split(" ")
    assert parts[:len(startup_flags)] == startup_flags
    assert "--lang=zh-CN" in parts[:len(startup_flags)]
    assert "--accept-lang=zh-CN,zh" in parts[:len(startup_flags)]
    assert parts[len(startup_flags)] == f"{CHROME_SPKI_FLAG}={expected}"
    assert len(parts) == len(startup_flags) + 2
    assert parts[-1].startswith(
        BROWSER_CHROMIUM_APP_FLAG + "https://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH + "?ticket="
    )
    # 中文 locale 环境变量在 https 模式下同样注入。
    assert _env_value(args, "LANG") == BROWSER_LOCALE
    assert _env_value(args, "LC_ALL") == BROWSER_LOCALE
    assert _env_value(args, "LANGUAGE") == BROWSER_LANGUAGE
    # 默认低画质 / 仅视频流环境变量在 https（SPKI）模式下同样注入。
    _assert_browser_stream_env(args)
    bootstrap_url = _chrome_cli_url(chrome_cli)
    assert bootstrap_url.startswith("https://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH + "?ticket=")
    # 只放行该证书公钥指纹，不使用全局忽略证书错误的参数。
    assert all("--ignore-certificate-errors" != token for token in args)
    assert all(not token.startswith("--ignore-certificate-errors=") for token in args)
    ticket = parse_qs(urlsplit(bootstrap_url).query)["ticket"][0]
    assert service.browser.consume_bootstrap_ticket(ticket)["user_id"] == "user1"

    # 证书轮换后（SPKI 变化）下次进入必须重建容器并换用新指纹。
    _generate_ec_cert_pair(cert, key)
    rotated = service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert rotated["status"] == "running"
    assert len(docker.runs) == 2
    rotated_expected = _expected_spki_fingerprint(cert)
    assert rotated_expected != expected
    rotated_cli = _env_value(docker.runs[1]["args"], "CHROME_CLI")
    rotated_parts = rotated_cli.split(" ")
    assert rotated_parts[:len(startup_flags)] == startup_flags
    assert rotated_parts[len(startup_flags)] == f"{CHROME_SPKI_FLAG}={rotated_expected}"
    assert rotated_parts[-1].startswith(
        BROWSER_CHROMIUM_APP_FLAG + "https://host.docker.internal:8765" + BROWSER_BOOTSTRAP_PATH + "?ticket="
    )
    assert docker.containers[docker.runs[0]["container_id"]]["running"] is False


def test_https_mode_spki_failure_keeps_plain_bootstrap_url(
    service, linux_home, wm_paths, self_signed_cert, monkeypatch, caplog
) -> None:
    _configure(service, home=linux_home)
    cert, key = self_signed_cert
    _write_https_server_config(wm_paths, cert, key)
    _clear_explicit_browser_internal_base(service)
    docker = _install_fakes(service, home=linux_home)

    import agent_bridge.agent_workspace.browser_service as browser_service_module

    def fail_spki(_path):
        raise RuntimeError("boom")

    monkeypatch.setattr(browser_service_module, "certificate_spki_sha256_base64", fail_spki)
    with caplog.at_level(logging.WARNING, logger="agent_bridge.agent_workspace.browser_service"):
        session = service.browser.ensure_session(
            "user1", user_name="用户一", agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )
    assert session["status"] == "running"
    chrome_cli = _env_value(docker.runs[0]["args"], "CHROME_CLI")
    assert CHROME_SPKI_FLAG not in chrome_cli
    assert "--lang=zh-CN" in chrome_cli.split(" ")
    assert "--accept-lang=zh-CN,zh" in chrome_cli.split(" ")
    assert chrome_cli.startswith(
        BROWSER_CHROMIUM_STARTUP_FLAGS + " " + BROWSER_CHROMIUM_APP_FLAG
        + "https://host.docker.internal:8765"
        + BROWSER_BOOTSTRAP_PATH + "?ticket="
    )
    assert any("SPKI" in record.getMessage() for record in caplog.records)


def test_wm_rc_xml_maximizes_windows_keeps_switching_and_blocks_close_shortcuts() -> None:
    import xml.etree.ElementTree as ET

    xml_text = browser_wm_rc_xml()
    root = ET.fromstring(xml_text)
    ns = {"o": "http://openbox.org/3.4/rc"}
    applications = root.findall("o:applications/o:application", ns)
    assert any(
        app.attrib.get("class") == "*"
        and app.findtext("o:maximized", namespaces=ns) == "yes"
        for app in applications
    )
    keybinds = {
        node.attrib["key"]: node.find("o:action", ns)
        for node in root.findall("o:keyboard/o:keybind", ns)
    }
    assert keybinds["A-Tab"].attrib["name"] == "NextWindow"
    assert keybinds["A-S-Tab"].attrib["name"] == "PreviousWindow"
    for key in ("C-w", "C-S-w", "C-F4", "A-F4", "C-S-q", "C-t", "C-S-t", "C-S-n"):
        action = keybinds[key]
        assert action.attrib["name"] == "Execute"
        assert action.findtext("o:command", namespaces=ns) == "/usr/bin/true"
    assert "Close" not in xml_text
    assert "Kill" not in xml_text


def test_wm_rc_file_is_written_atomically_and_reused(service, linux_home) -> None:
    _configure(service, home=linux_home)
    _install_fakes(service, home=linux_home)
    path = service.browser._write_wm_rc_file()
    assert path == service.browser._state_dir() / BROWSER_WM_RC_FILENAME
    assert path.stat().st_mode & 0o777 == 0o644
    assert service.browser._state_dir().stat().st_mode & 0o777 == 0o700
    first_inode = path.stat().st_ino
    # 内容一致时不重写文件
    assert service.browser._write_wm_rc_file() == path
    assert path.stat().st_ino == first_inode
    assert path.read_text(encoding="utf-8") == browser_wm_rc_xml()


def test_config_digest_tracks_desktop_panel_env(service, linux_home, monkeypatch) -> None:
    from agent_bridge.agent_workspace import browser_service as browser_module

    _configure(service, home=linux_home)
    config = service.browser._config()
    download = browser_download_dir(linux_home, "user1")
    original = service.browser._config_digest(
        config, "http://host.docker.internal:8765", None, download_dir=download
    )
    monkeypatch.setattr(
        browser_module,
        "BROWSER_DESKTOP_ENV",
        tuple(
            (name, "bottom" if name == "SELKIES_DESKTOP_PANEL_POSITION" else value)
            for name, value in browser_module.BROWSER_DESKTOP_ENV
        ),
    )
    changed = service.browser._config_digest(
        config, "http://host.docker.internal:8765", None, download_dir=download
    )
    assert changed != original


class GpuFakeDocker(FakeDocker):
    """可注入 GPU 探测结果与启动失败/启动后退出行为的 Docker 替身。"""

    def __init__(
        self,
        *,
        gpu_caps: dict | None = None,
        fail_gpu_runs: int = 0,
        exit_gpu_runs: int = 0,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.gpu_caps = dict(gpu_caps or {})
        self.fail_gpu_runs = fail_gpu_runs
        self.failed_gpu_runs = 0
        self.exit_gpu_runs = exit_gpu_runs
        self.exited_gpu_runs = 0
        self.gpu_probe_calls: list[tuple[bool, bool]] = []

    def gpu_capabilities(self, *, need_nvidia: bool = True, need_vaapi: bool = True) -> dict:
        self.gpu_probe_calls.append((need_nvidia, need_vaapi))
        caps = dict(self.gpu_caps)
        if not need_nvidia:
            caps.update({"nvidia_devices": False, "nvidia_runtime": False, "nvidia_cdi": False})
        if not need_vaapi:
            caps["vaapi_devices"] = []
        return caps

    def runtime_kind(self) -> str:
        return self.runtime or "docker"

    def run_detached(self, args: list[str], *, timeout: float = 60.0) -> str:
        gpu_args = _has_gpu_run_args(args)
        if self.fail_gpu_runs and gpu_args:
            self.fail_gpu_runs -= 1
            self.failed_gpu_runs += 1
            raise BrowserContainerError("GPU 设备初始化失败")
        container_id = super().run_detached(args, timeout=timeout)
        if self.exit_gpu_runs and gpu_args:
            self.exit_gpu_runs -= 1
            self.exited_gpu_runs += 1
            with self.lock:
                self.containers[container_id]["running"] = False
        return container_id


def _has_gpu_run_args(args: list[str]) -> bool:
    if "--gpus" in args:
        return True
    return any(
        token.startswith("nvidia.com/gpu=") or ":/dev/dri" in token
        for token in args
    )


def _save_gpu_config(
    service,
    *,
    mode: str = "auto",
    device: str = "",
    method: str = "auto",
    enabled: bool | None = None,
) -> None:
    extra = {} if enabled is None else {"browser_enabled": enabled}
    service.dsh_configs.save_runtime_config(
        "root",
        web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
        idle_timeout_minutes=120,
        base_url="http://model.internal/v1",
        available_models=["gpt-x"],
        browser_internal_base_url="http://host.docker.internal:8765",
        browser_gpu_mode=mode,
        browser_gpu_device=device,
        browser_gpu_method=method,
        **extra,
    )


def test_gpu_config_api_defaults_round_trip_and_validation(browser_app) -> None:
    app, _service, _docker, _home = browser_app
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        path = "/api/v1/agent-workspace/runtime-config"
        current = client.get(path, headers=headers).json()
        assert current["browser_gpu_mode"] == "auto"
        assert current["browser_gpu_device"] == ""
        assert current["browser_gpu_method"] == "auto"

        saved = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "browser_gpu_mode": "nvidia",
                "browser_gpu_device": "0,1",
                "browser_gpu_method": "cdi",
                "expected_edit_token": current["edit_token"],
            },
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["browser_gpu_mode"] == "nvidia"
        assert body["browser_gpu_device"] == "0,1"
        assert body["browser_gpu_method"] == "cdi"

        # 旧客户端省略 GPU 字段时保留已保存值。
        legacy = client.put(
            path,
            headers=headers,
            json={
                "web_command": body["web_command"],
                "idle_timeout_minutes": body["idle_timeout_minutes"],
                "base_url": body["base_url"],
                "available_models": body["available_models"],
                "expected_edit_token": body["edit_token"],
            },
        )
        assert legacy.status_code == 200, legacy.text
        assert legacy.json()["browser_gpu_mode"] == "nvidia"
        assert legacy.json()["browser_gpu_device"] == "0,1"
        assert legacy.json()["browser_gpu_method"] == "cdi"

        for invalid in (
            {"browser_gpu_mode": "metal"},
            {"browser_gpu_method": "runtime"},
            {"browser_gpu_mode": "vaapi", "browser_gpu_device": "/dev/sda"},
            {"browser_gpu_mode": "vaapi", "browser_gpu_device": "/dev/dri/card0"},
            {"browser_gpu_mode": "nvidia", "browser_gpu_device": "/dev/dri/renderD128"},
            {"browser_gpu_mode": "auto", "browser_gpu_device": "/dev/dri/renderD128"},
            {"browser_gpu_mode": "off", "browser_gpu_device": "0"},
            {"browser_gpu_device": "-1"},
            {"browser_gpu_device": "0 1"},
        ):
            current = client.get(path, headers=headers).json()
            rejected = client.put(
                path,
                headers=headers,
                json={
                    "web_command": current["web_command"],
                    "idle_timeout_minutes": current["idle_timeout_minutes"],
                    "base_url": current["base_url"],
                    "available_models": current["available_models"],
                    "expected_edit_token": current["edit_token"],
                    **invalid,
                },
            )
            assert rejected.status_code in {400, 422}, (invalid, rejected.status_code, rejected.text)

        # VAAPI 合法渲染节点路径可保存。
        current = client.get(path, headers=headers).json()
        vaapi = client.put(
            path,
            headers=headers,
            json={
                "web_command": current["web_command"],
                "idle_timeout_minutes": current["idle_timeout_minutes"],
                "base_url": current["base_url"],
                "available_models": current["available_models"],
                "browser_gpu_mode": "vaapi",
                "browser_gpu_device": "/dev/dri/renderD128",
                "browser_gpu_method": "auto",
                "expected_edit_token": current["edit_token"],
            },
        )
        assert vaapi.status_code == 200, vaapi.text
        assert vaapi.json()["browser_gpu_device"] == "/dev/dri/renderD128"


def test_gpu_mode_switch_auto_discards_incompatible_device(browser_app) -> None:
    app, _service, _docker, _home = browser_app
    with TestClient(app) as client:
        headers = {"X-Agent-Bridge-User": "root"}
        path = "/api/v1/agent-workspace/runtime-config"

        def save(**fields) -> object:
            current = client.get(path, headers=headers).json()
            return client.put(
                path,
                headers=headers,
                json={
                    "web_command": current["web_command"],
                    "idle_timeout_minutes": current["idle_timeout_minutes"],
                    "base_url": current["base_url"],
                    "available_models": current["available_models"],
                    "expected_edit_token": current["edit_token"],
                    **fields,
                },
            )

        saved = save(browser_gpu_mode="nvidia", browser_gpu_device="0")
        assert saved.status_code == 200, saved.text

        # 仅切到 vaapi、未显式提交设备：旧 NVIDIA 设备自动丢弃。
        switched = save(browser_gpu_mode="vaapi")
        assert switched.status_code == 200, switched.text
        assert switched.json()["browser_gpu_mode"] == "vaapi"
        assert switched.json()["browser_gpu_device"] == ""

        saved = save(browser_gpu_device="/dev/dri/renderD128")
        assert saved.status_code == 200, saved.text
        assert saved.json()["browser_gpu_device"] == "/dev/dri/renderD128"

        # 仅切到 auto、未显式提交设备：旧 VAAPI 路径自动丢弃，不会保存后静默回退 CPU。
        switched = save(browser_gpu_mode="auto")
        assert switched.status_code == 200, switched.text
        assert switched.json()["browser_gpu_mode"] == "auto"
        assert switched.json()["browser_gpu_device"] == ""

        # auto 与 nvidia 共享 NVIDIA 选择器语义：兼容设备保留。
        saved = save(browser_gpu_mode="auto", browser_gpu_device="0")
        assert saved.status_code == 200, saved.text
        switched = save(browser_gpu_mode="nvidia")
        assert switched.status_code == 200, switched.text
        assert switched.json()["browser_gpu_device"] == "0"

        # 切到 off 自动丢弃旧设备；off 模式不允许显式设备。
        switched = save(browser_gpu_mode="off")
        assert switched.status_code == 200, switched.text
        assert switched.json()["browser_gpu_device"] == ""

        # 显式提交不兼容设备返回清晰字段归属错误。
        for payload, expected in (
            ({"browser_gpu_mode": "nvidia", "browser_gpu_device": "0"}, None),
            ({"browser_gpu_mode": "vaapi", "browser_gpu_device": "0"}, "VAAPI"),
            ({"browser_gpu_mode": "nvidia", "browser_gpu_device": "/dev/dri/renderD128"}, "NVIDIA"),
            ({"browser_gpu_mode": "auto", "browser_gpu_device": "/dev/dri/renderD128"}, "auto"),
            ({"browser_gpu_mode": "off", "browser_gpu_device": "0"}, "关闭"),
        ):
            response = save(**payload)
            if expected is None:
                assert response.status_code == 200, response.text
            else:
                assert response.status_code == 400, (payload, response.status_code, response.text)
                assert expected in response.text, (payload, response.text)


def test_gpu_config_drives_container_args_state_and_rebuild(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = GpuFakeDocker(gpu_caps={"nvidia_devices": True, "nvidia_runtime": True})
    _install_fakes(service, home=linux_home, docker=docker)
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")

    first = service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1
    args = docker.runs[0]["args"]
    assert args[args.index("--gpus") + 1] == "device=0"
    assert _env_value(args, "NVIDIA_VISIBLE_DEVICES") == "0"
    assert _env_value(args, "NVIDIA_DRIVER_CAPABILITIES") == "compute,video,utility"
    assert "--privileged" not in args
    assert not any("docker.sock" in token for token in args)
    # 保留现有编码器/画质/帧率参数：GPU 模式不注入 SELKIES_ENCODER。
    _assert_browser_stream_env(args)
    state = service.browser._read_state("user1")
    assert state["gpu_mode"] == "nvidia"
    assert state["gpu_device"] == "0"
    assert state["gpu_method"] == "auto"
    assert state["gpu_effective"] == "nvidia"
    assert state["gpu_effective_method"] == "gpus"
    assert state["gpu_effective_device"] == "0"
    assert state["gpu_fallback"] is False
    assert first["status"] == "running"
    availability = service.browser.availability()
    assert availability["available"] is True
    assert availability["gpu"]["plan"]["mode"] == "nvidia"
    assert availability["gpu"]["plan"]["effective"] == "nvidia"
    assert availability["gpu"]["plan"]["effective_method"] == "gpus"
    assert availability["gpu"]["plan"]["effective_device"] == "0"
    assert availability["gpu"]["plan"]["hardware"] is True
    assert availability["gpu"]["runtime"] is None
    availability_for_user = service.browser.availability(user_id="user1")
    assert availability_for_user["gpu"]["runtime"] == {
        "effective": "nvidia",
        "effective_method": "gpus",
        "effective_device": "0",
        "fallback": False,
        "reason": "",
    }
    runtime_rows = service.browser.list_runtimes("root")
    assert runtime_rows[0]["gpu_effective"] == "nvidia"
    assert "selkies_password" not in runtime_rows[0]

    # 相同目标与配置复用容器，不重复启动。
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1

    # 修改 GPU 设备后重建，并使用新选择器。
    _save_gpu_config(service, mode="nvidia", device="1", method="auto")
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert docker.runs[1]["args"][docker.runs[1]["args"].index("--gpus") + 1] == "device=1"
    assert service.browser._read_state("user1")["gpu_device"] == "1"


def test_gpu_auto_detects_podman_cdi_and_vaapi_explicit(service, linux_home) -> None:
    _configure(service, home=linux_home)
    podman = GpuFakeDocker(
        runtime="podman",
        gpu_caps={"nvidia_devices": True, "nvidia_cdi": True},
    )
    _install_fakes(service, home=linux_home, docker=podman)
    # 默认 auto 配置无需显式保存，自动使用 Podman CDI。
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    args = podman.runs[0]["args"]
    assert "nvidia.com/gpu=all" in args
    assert "--gpus" not in args
    state = service.browser._read_state("user1")
    assert state["container_runtime"] == "podman"
    assert state["gpu_effective"] == "nvidia"
    assert state["gpu_effective_method"] == "cdi"
    assert state["gpu_effective_device"] == "all"

    # VAAPI 显式模式只透传 /dev/dri；仍保持现有 CPU 流参数。
    vaapi = GpuFakeDocker(gpu_caps={"vaapi_devices": ["/dev/dri/renderD128"]})
    service.browser._docker = vaapi
    vaapi.ticket_consumer = service.browser.consume_bootstrap_ticket
    service.browser._clear_availability_cache()
    _save_gpu_config(service, mode="vaapi", device="/dev/dri/renderD128", method="auto")
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(vaapi.runs) == 1
    vaapi_args = vaapi.runs[0]["args"]
    assert "/dev/dri/renderD128:/dev/dri/renderD128" in vaapi_args
    assert _env_value(vaapi_args, "SELKIES_USE_CPU") is None
    _assert_browser_stream_env(vaapi_args)
    state = service.browser._read_state("user1")
    assert state["gpu_effective"] == "vaapi"
    assert state["gpu_effective_method"] == "device"
    assert state["gpu_effective_device"] == "/dev/dri/renderD128"


def test_gpu_detection_change_and_start_failure_fallback_to_cpu(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = GpuFakeDocker(gpu_caps={})
    _install_fakes(service, home=linux_home, docker=docker)

    # 无 GPU 时：自动模式按现有 CPU 参数启动，不注入额外环境变量。
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1
    assert not _has_gpu_run_args(docker.runs[0]["args"])
    assert _env_value(docker.runs[0]["args"], "SELKIES_USE_CPU") is None
    state = service.browser._read_state("user1")
    assert state["gpu_effective"] == "cpu"
    assert state["gpu_fallback"] is False
    assert "NVIDIA" in state["gpu_reason"]

    # GPU 出现后：请求配置未变但生效状态不一致，自动重建为 GPU 容器。
    docker.gpu_caps = {"nvidia_devices": True, "nvidia_runtime": True}
    service.browser._clear_availability_cache()
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert docker.runs[1]["args"][docker.runs[1]["args"].index("--gpus") + 1] == "all"
    state = service.browser._read_state("user1")
    assert state["gpu_effective"] == "nvidia"
    assert state["gpu_fallback"] is False

    # GPU 容器启动失败：清理后以纯 CPU 参数回退重试一次并成功。
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")
    docker.fail_gpu_runs = 1
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert docker.failed_gpu_runs == 1
    assert len(docker.runs) == 3
    fallback_args = docker.runs[-1]["args"]
    assert not _has_gpu_run_args(fallback_args)
    assert _env_value(fallback_args, "SELKIES_USE_CPU") == "true"
    assert _env_value(fallback_args, "NVIDIA_VISIBLE_DEVICES") is None
    _assert_browser_stream_env(fallback_args)
    state = service.browser._read_state("user1")
    assert state["gpu_effective"] == "cpu"
    assert state["gpu_fallback"] is True
    assert state["gpu_mode"] == "nvidia"
    assert state["gpu_device"] == "0"
    assert "回退 CPU" in state["gpu_reason"]
    assert state["container_id"] == docker.runs[-1]["container_id"]

    # 回退后的容器保持复用，不重复尝试失败的 GPU 启动。
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert docker.failed_gpu_runs == 1
    assert len(docker.runs) == 3

    # GPU 探测消失后，回退 CPU 状态的容器仍可复用（计划同样为 CPU）。
    docker.gpu_caps = {}
    service.browser._clear_availability_cache()
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 3


def test_gpu_container_exit_after_start_falls_back_to_cpu(
    service, linux_home, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import browser_service as browser_module

    _configure(service, home=linux_home)
    docker = GpuFakeDocker(
        gpu_caps={"nvidia_devices": True, "nvidia_runtime": True},
        exit_gpu_runs=1,
    )
    _install_fakes(service, home=linux_home, docker=docker)
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")
    # GPU 容器启动后退出：就绪探测失败，回退 CPU 后才就绪。
    service.browser._probe_http = (
        lambda port, state=None: bool(state and state.get("gpu_effective") == "cpu")
    )
    monkeypatch.setattr(browser_module.time, "sleep", lambda _seconds: None)

    session = service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert session["status"] == "running"
    assert docker.exited_gpu_runs == 1
    assert len(docker.runs) == 2
    first_id = docker.runs[0]["container_id"]
    second_id = docker.runs[1]["container_id"]
    assert first_id in docker.removed
    assert docker.containers[first_id]["running"] is False
    assert docker.containers[second_id]["running"] is True
    fallback_args = docker.runs[1]["args"]
    assert not _has_gpu_run_args(fallback_args)
    assert _env_value(fallback_args, "SELKIES_USE_CPU") == "true"
    assert _env_value(fallback_args, "NVIDIA_VISIBLE_DEVICES") is None
    _assert_browser_stream_env(fallback_args)
    state = service.browser._read_state("user1")
    assert state["gpu_mode"] == "nvidia"
    assert state["gpu_device"] == "0"
    assert state["gpu_effective"] == "cpu"
    assert state["gpu_effective_method"] == ""
    assert state["gpu_effective_device"] == ""
    assert state["gpu_fallback"] is True
    assert "未就绪" in state["gpu_reason"]
    assert "回退 CPU" in state["gpu_reason"]
    assert state["container_id"] == second_id
    # availability 同时区分下次启动计划与最新运行态回退。
    availability = service.browser.availability(user_id="user1")
    assert availability["gpu"]["plan"]["hardware"] is True
    assert availability["gpu"]["plan"]["effective"] == "nvidia"
    assert availability["gpu"]["runtime"]["effective"] == "cpu"
    assert availability["gpu"]["runtime"]["fallback"] is True
    assert "未就绪" in availability["gpu"]["runtime"]["reason"]


@pytest.mark.parametrize("failure_mode", ["run-error", "exit-after-start"])
def test_gpu_fallback_revokes_failed_attempt_bootstrap_ticket(
    service, linux_home, monkeypatch, failure_mode
) -> None:
    from agent_bridge.agent_workspace import browser_service as browser_module

    _configure(service, home=linux_home)
    docker = GpuFakeDocker(
        gpu_caps={"nvidia_devices": True, "nvidia_runtime": True},
        fail_gpu_runs=1 if failure_mode == "run-error" else 0,
        exit_gpu_runs=1 if failure_mode == "exit-after-start" else 0,
    )
    _install_fakes(service, home=linux_home, docker=docker)
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")
    if failure_mode == "exit-after-start":
        service.browser._probe_http = (
            lambda port, state=None: bool(state and state.get("gpu_effective") == "cpu")
        )
        monkeypatch.setattr(browser_module.time, "sleep", lambda _seconds: None)

    issued: list[str] = []
    revoked: list[str] = []
    original_issue = service.browser._tickets.issue
    original_revoke = service.browser._tickets.revoke

    def record_issue(*args, **kwargs):
        token = original_issue(*args, **kwargs)
        issued.append(token)
        return token

    def record_revoke(token: str) -> None:
        revoked.append(token)
        original_revoke(token)

    monkeypatch.setattr(service.browser._tickets, "issue", record_issue)
    monkeypatch.setattr(service.browser._tickets, "revoke", record_revoke)

    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(issued) == 2
    # 首轮失败尝试的引导票据显式撤销，不会留到 TTL 过期；重试签发并使用新票据。
    assert issued[0] in revoked
    assert issued[1] not in revoked
    assert issued[0] != issued[1]
    assert service.browser.consume_bootstrap_ticket(issued[0]) is None
    assert service.browser.consume_bootstrap_ticket(issued[1]) is not None


def test_gpu_readiness_timeout_falls_back_to_cpu(
    service, linux_home, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import browser_service as browser_module

    _configure(service, home=linux_home)
    docker = GpuFakeDocker(gpu_caps={"nvidia_devices": True, "nvidia_runtime": True})
    _install_fakes(service, home=linux_home, docker=docker)
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")
    monkeypatch.setattr(browser_module, "BROWSER_STARTUP_TIMEOUT_SECONDS", 0.05)
    # 容器存活但就绪探测一直失败；CPU 回退后立即就绪。
    service.browser._probe_http = (
        lambda port, state=None: bool(state and state.get("gpu_effective") == "cpu")
    )

    session = service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert session["status"] == "running"
    assert len(docker.runs) == 2
    first_id = docker.runs[0]["container_id"]
    second_id = docker.runs[1]["container_id"]
    assert first_id in docker.removed
    assert docker.containers[first_id]["running"] is False
    fallback_args = docker.runs[1]["args"]
    assert not _has_gpu_run_args(fallback_args)
    assert _env_value(fallback_args, "SELKIES_USE_CPU") == "true"
    state = service.browser._read_state("user1")
    assert state["gpu_effective"] == "cpu"
    assert state["gpu_fallback"] is True
    assert "未就绪" in state["gpu_reason"]
    assert state["container_id"] == second_id


def test_gpu_off_and_disabled_browser_skip_host_probe(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = GpuFakeDocker(
        gpu_caps={
            "nvidia_devices": True,
            "nvidia_runtime": True,
            "vaapi_devices": ["/dev/dri/renderD128"],
        }
    )
    _install_fakes(service, home=linux_home, docker=docker)
    _save_gpu_config(service, mode="off", device="", method="auto")

    availability = service.browser.availability()
    assert availability["gpu"]["plan"]["effective"] == "cpu"
    assert "关闭" in availability["gpu"]["plan"]["reason"]
    assert docker.gpu_probe_calls == []
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert docker.gpu_probe_calls == []
    assert not _has_gpu_run_args(docker.runs[0]["args"])

    # 移除旧容器与状态后切换到 VAAPI：只探测 /dev/dri，不触碰 NVIDIA/Docker 运行时。
    docker.gpu_probe_calls.clear()
    service.browser._stop_user_container("user1", strict=False)
    _save_gpu_config(service, mode="vaapi", device="", method="auto")
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert docker.gpu_probe_calls == [(False, True)]
    assert availability["gpu"]["plan"]["effective"] == "vaapi"
    assert availability["gpu"]["plan"]["effective_device"] == "/dev/dri"

    # auto/nvidia：只探测 NVIDIA 设备与运行时，不扫描 /dev/dri。
    docker.gpu_probe_calls.clear()
    _save_gpu_config(service, mode="auto", device="", method="auto")
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert docker.gpu_probe_calls == [(True, False)]
    assert availability["gpu"]["plan"]["effective"] == "nvidia"

    # 浏览器关闭时即使配置为 auto 也不执行宿主探测。
    docker.gpu_probe_calls.clear()
    _save_gpu_config(service, mode="auto", device="", method="auto", enabled=False)
    service.browser._clear_availability_cache()
    availability = service.browser.availability()
    assert availability["enabled"] is False
    assert availability["gpu"]["plan"]["effective"] == "cpu"
    assert "关闭" in availability["gpu"]["plan"]["reason"]
    assert docker.gpu_probe_calls == []


def test_browser_status_api_exposes_gpu_plan_and_non_empty_runtime(browser_app) -> None:
    app, service, _docker, home = browser_app
    docker = GpuFakeDocker(
        gpu_caps={"nvidia_devices": True, "nvidia_runtime": True},
        fail_gpu_runs=1,
    )
    _install_fakes(service, home=home, docker=docker)
    _save_gpu_config(service, mode="nvidia", device="0", method="auto")

    with TestClient(app) as client:
        service.browser.ensure_session(
            "user1", user_name="用户一", agent="dsh", scope="personal",
            profile_key=None, target_path="/agent-workspace/",
        )
        # 当前用户读取到自己最新实例的 GPU 回退运行态。
        response = client.get(
            "/api/v1/agent-workspace/browser/status",
            headers={"X-Agent-Bridge-User": "user1"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["gpu"]["plan"]["mode"] == "nvidia"
        assert body["gpu"]["plan"]["effective"] == "nvidia"
        assert body["gpu"]["plan"]["hardware"] is True
        assert body["gpu"]["runtime"] == {
            "effective": "cpu",
            "effective_method": "",
            "effective_device": "",
            "fallback": True,
            "reason": body["gpu"]["runtime"]["reason"],
        }
        assert "回退 CPU" in body["gpu"]["runtime"]["reason"]

        # 状态按当前登录身份隔离：管理员/其他身份只看到自己的运行态，不串入 user1 的回退记录。
        admin_response = client.get(
            "/api/v1/agent-workspace/browser/status",
            headers={"X-Agent-Bridge-User": "root"},
        )
        assert admin_response.status_code == 200, admin_response.text
        admin_body = admin_response.json()
        assert admin_body["gpu"]["plan"]["mode"] == "nvidia"
        assert admin_body["gpu"]["runtime"] is None


def test_browser_resolution_helper_and_stream_env() -> None:
    assert BROWSER_RESOLUTION_OPTIONS == ("auto", "1280x720", "1600x900", "1920x1080")
    assert DEFAULT_BROWSER_RESOLUTION == "1600x900"
    assert normalize_browser_resolution(" 1920X1080 ") == "1920x1080"
    assert normalize_browser_resolution("auto") == "auto"
    with pytest.raises(ValidationError):
        normalize_browser_resolution("2560x1440")
    with pytest.raises(ValidationError):
        normalize_browser_resolution("")

    assert dict(browser_resolution_env()) == {
        "SELKIES_MANUAL_WIDTH": "1600",
        "SELKIES_MANUAL_HEIGHT": "900",
        "SELKIES_MANUAL_RESOLUTION": "true",
    }
    assert dict(browser_resolution_env("1280x720")) == {
        "SELKIES_MANUAL_WIDTH": "1280",
        "SELKIES_MANUAL_HEIGHT": "720",
        "SELKIES_MANUAL_RESOLUTION": "true",
    }
    # auto 只关闭手动锁定，不传 SELKIES_MANUAL_WIDTH/HEIGHT：Selkies 2.3.1 只要看到
    # 任一手动分辨率设置就会锁定手动模式，忽略客户端窗口 resize。
    assert dict(browser_resolution_env("auto")) == {
        "SELKIES_MANUAL_RESOLUTION": "false",
    }


def test_browser_preferences_api_defaults_round_trip_and_isolation(browser_app) -> None:
    app, _service, _docker, _home = browser_app
    with TestClient(app, base_url="http://localhost") as client:
        path = "/api/v1/agent-workspace/browser/preferences"
        assert client.get(path).status_code == 401

        user1_headers = {"X-Agent-Bridge-User": "user1"}
        user2_headers = {"X-Agent-Bridge-User": "user2"}
        initial = client.get(path, headers=user1_headers)
        assert initial.status_code == 200, initial.text
        initial_body = initial.json()
        assert initial_body["resolution"] == "1600x900"
        assert initial_body["options"] == ["auto", "1280x720", "1600x900", "1920x1080"]
        assert initial_body["default_resolution"] == "1600x900"

        cross = client.put(
            path,
            headers={**user1_headers, "Origin": "https://evil.example"},
            json={"resolution": "1920x1080"},
        )
        assert cross.status_code == 403

        saved = client.put(path, headers=user1_headers, json={"resolution": "1920x1080"})
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["resolution"] == "1920x1080"
        assert body["updated_at"]
        assert client.get(path, headers=user1_headers).json()["resolution"] == "1920x1080"
        # 其他用户保持默认，互不影响。
        assert client.get(path, headers=user2_headers).json()["resolution"] == "1600x900"

        auto = client.put(path, headers=user1_headers, json={"resolution": "auto"})
        assert auto.status_code == 200, auto.text
        assert auto.json()["resolution"] == "auto"

        rejected = client.put(path, headers=user1_headers, json={"resolution": "2560x1440"})
        assert rejected.status_code == 400
        assert "分辨率" in rejected.json()["detail"]


def test_retired_remote_config_and_state_are_inert_after_upgrade(browser_app) -> None:
    app, service, docker, _home = browser_app
    with service.store.connect() as conn:
        conn.execute("ALTER TABLE dsh_runtime_config ADD browser_remote_ssh_target TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE dsh_runtime_config SET browser_remote_ssh_target = 'root@retired.invalid'")
        conn.execute(
            "ALTER TABLE browser_user_preferences ADD runtime_location TEXT NOT NULL DEFAULT 'local'"
        )
        conn.execute(
            """
            INSERT INTO browser_user_preferences (user_id, resolution, updated_at, runtime_location)
            VALUES ('user1', '1280x720', '2026-12-27T00:00:00Z', 'remote')
            """
        )
    service.store.init_schema()
    old_record = json.dumps({
        "user_id": "user1",
        "runtime_kind": "remote",
        "container_id": "old-remote-container",
        "remote_proxy_target": "http://retired.invalid:58900",
        "tunnel_pid": 1234,
        "port": 58900,
    })
    old_state = service.browser._state_path("user1")
    old_state.parent.mkdir(parents=True, exist_ok=True)
    old_state.write_text(old_record, encoding="utf-8")

    assert service.browser.recover() == {"stopped": 0, "cleaned": 0}
    assert service.browser.stop_all() == {"stopped": 0}
    assert service.browser.require_proxy_target("user1") is None
    assert old_state.read_text(encoding="utf-8") == old_record

    headers = {"X-Agent-Bridge-User": "user1"}
    prefix = "/api/v1/agent-workspace/browser"
    with TestClient(app, base_url="http://localhost") as client:
        prefs = client.get(f"{prefix}/preferences", headers=headers).json()
        assert prefs["resolution"] == "1280x720"
        assert "runtime_location" not in prefs
        assert client.get(f"{prefix}/remote-status", headers=headers).status_code == 404
        assert client.put(
            f"{prefix}/preferences", headers=headers, json={"runtime_location": "remote"}
        ).status_code == 422
        status = client.get(f"{prefix}/status", headers=headers).json()
        assert status["available"]
        assert status["status"] == "stopped"
        session = client.post(
            f"{prefix}/session", headers=headers, json={"agent": "dsh"}
        )
        assert session.status_code == 200, session.text
        assert _arg_after(docker.runs[0]["args"], "-p").startswith("127.0.0.1:")
        assert _env_value(docker.runs[0]["args"], "SELKIES_MANUAL_WIDTH") == "1280"
        assert "old-remote-container" not in docker.removed
        assert "retired.invalid" not in str(docker.runs)
        archives = list(old_state.parent.glob(f"retired-remote-*/{old_state.name}"))
        assert len(archives) == 1
        assert archives[0].read_text(encoding="utf-8") == old_record

        saved = client.put(
            f"{prefix}/preferences",
            headers=headers,
            json={"resolution": "1920x1080", "runtime_location": "remote"},
        )
        assert saved.status_code == 200
        assert saved.json()["resolution"] == "1920x1080"
    with service.store.connect() as conn:
        assert conn.execute("SELECT runtime_location FROM browser_user_preferences").fetchone()[0] == "remote"
        assert conn.execute("SELECT browser_remote_ssh_target FROM dsh_runtime_config").fetchone()[0] == "root@retired.invalid"


def test_browser_resolution_preference_rebuilds_container_and_applies_env(service, linux_home) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)

    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 1
    first = docker.runs[0]
    _assert_browser_stream_env(first["args"], resolution="1600x900")
    assert service.browser._read_state("user1")["resolution"] == "1600x900"

    # 偏好变化纳入 config_digest：下次进入必须停止旧容器并重建。
    service.dsh_configs.save_browser_preferences("user1", "1920x1080")
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    second = docker.runs[1]
    _assert_browser_stream_env(second["args"], resolution="1920x1080")
    assert docker.containers[first["container_id"]]["running"] is False
    assert service.browser._read_state("user1")["resolution"] == "1920x1080"

    # 偏好未变化时继续复用存量容器，不重复重建。
    service.dsh_configs.save_browser_preferences("user1", "1920x1080")
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 2
    assert docker.containers[second["container_id"]]["running"] is True

    # 切换自适应：重建并关闭 Selkies 手动分辨率锁定。
    service.dsh_configs.save_browser_preferences("user1", "auto")
    service.browser.ensure_session(
        "user1", user_name="用户一", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 3
    _assert_browser_stream_env(docker.runs[2]["args"], resolution="auto")
    assert docker.containers[second["container_id"]]["running"] is False
    assert service.browser._read_state("user1")["resolution"] == "auto"

    # 其他用户仍使用默认 1600x900。
    service.browser.ensure_session(
        "user2", user_name="用户二", agent="dsh", scope="personal",
        profile_key=None, target_path="/agent-workspace/",
    )
    assert len(docker.runs) == 4
    _assert_browser_stream_env(docker.runs[3]["args"], resolution="1600x900")


def test_browser_resolution_is_part_of_config_digest(service, linux_home) -> None:
    _configure(service, home=linux_home)
    config = service.browser._config()
    download = browser_download_dir(linux_home, "user1")
    base = service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        download_dir=download,
        resolution="1600x900",
    )
    assert base == service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        download_dir=download,
    )
    assert base != service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        download_dir=download,
        resolution="auto",
    )
    assert base != service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        download_dir=download,
        resolution="1920x1080",
    )


def test_browser_resource_normalizers_cpu_integer_and_memory_gb_decimals() -> None:
    from agent_bridge.dsh.config import (
        _saved_browser_cpus,
        normalize_browser_cpus,
        normalize_browser_memory_mb,
    )

    # 界面按 GB 输入小数并换算成 MB：1.5 GB = 1536 MB，4.5 GB = 4608 MB。
    assert normalize_browser_memory_mb(1536) == 1536
    assert normalize_browser_memory_mb(4608) == 4608
    assert normalize_browser_memory_mb(256) == 256
    assert normalize_browser_memory_mb(65536) == 65536
    for bad_memory in (255, 65537, 1536.5, True, "abc"):
        with pytest.raises(ValidationError):
            normalize_browser_memory_mb(bad_memory)

    assert normalize_browser_cpus(2) == 2
    assert normalize_browser_cpus(2.0) == 2
    assert normalize_browser_cpus(64) == 64
    for bad_cpus in (0, 65, 1.5, True, "1.5"):
        with pytest.raises(ValidationError):
            normalize_browser_cpus(bad_cpus)
    # 旧版本可能存过小数 CPU；读取时回退默认值而不是阻断启动。
    assert _saved_browser_cpus(1.5) == 2
    assert _saved_browser_cpus(3.0) == 3


# 固定镜像 lscr.io/linuxserver/chromium:version-4e17f678 中
# /usr/share/selkies/web/selkies-core.js 的预检函数原文（commit 当时实测提取）。
_REAL_SELKIES_PREFLIGHT_SNIPPET = (
    "function yu(){return Pc(),window.isSecureContext?"
    "(window.VideoDecoder===void 0?"
    "(console.warn(`VideoDecoder API unavailable: the stream is pinned to the jpeg encoder.`),"
    "bu()):console.log(`Pre-flight checks passed: Secure context and VideoDecoder API are available.`),!0)"
    ":(console.error(`FATAL: Not in a secure context. WebCodecs require HTTPS.`),"
    "J&&(J.textContent=`Error: This application requires a secure connection (HTTPS). Please check the URL.`,"
    "J.classList.remove(`hidden`)),Ga&&Ga.classList.add(`hidden`),!1)}"
    "function bu(){H=`jpeg`,fo(`jpeg`,`no WebCodecs VideoDecoder`)}"
)


def test_patch_selkies_core_js_rewrites_only_insecure_branch() -> None:
    patched = patch_selkies_core_js(_REAL_SELKIES_PREFLIGHT_SNIPPET)
    assert patched is not None
    # 安全上下文分支（WebCodecs 可用 / VideoDecoder 缺失）保持原样。
    assert "VideoDecoder===void 0?(console.warn(`VideoDecoder API unavailable" in patched
    assert "console.log(`Pre-flight checks passed: Secure context and VideoDecoder API are available.`),!0" in patched
    assert "function bu(){H=`jpeg`,fo(`jpeg`,`no WebCodecs VideoDecoder`)}" in patched
    # 不安全上下文分支不再报错中止，改为告警并调用捕获到的 jpeg 回落函数成功返回。
    assert "FATAL: Not in a secure context" not in patched
    assert (
        "console.warn(`Selkies: insecure context; falling back to jpeg encoder.`),bu(),!0"
    ) in patched
    assert patched.startswith("function yu(){return Pc(),window.isSecureContext?(")

    # 回落函数名从预检表达式的字面量锚点捕获，不写死压缩变量名。
    renamed = _REAL_SELKIES_PREFLIGHT_SNIPPET.replace("bu", "q7")
    renamed_patched = patch_selkies_core_js(renamed)
    assert renamed_patched is not None
    assert (
        "console.warn(`Selkies: insecure context; falling back to jpeg encoder.`),q7(),!0"
    ) in renamed_patched
    assert "function q7(){H=`jpeg`" in renamed_patched

    # 上游改版/结构不匹配（含多次命中）必须返回 None，由调用方原样透传。
    assert patch_selkies_core_js("console.log('selkies');") is None
    assert patch_selkies_core_js(_REAL_SELKIES_PREFLIGHT_SNIPPET * 2) is None
    broken = _REAL_SELKIES_PREFLIGHT_SNIPPET.replace(
        "FATAL: Not in a secure context. WebCodecs require HTTPS.", "new message"
    )
    assert patch_selkies_core_js(broken) is None


def test_browser_proxy_patches_selkies_core_js_over_http_and_passes_through_https(
    browser_app, caplog
) -> None:
    app, service, _docker, _home = browser_app
    headers = {"X-Agent-Bridge-User": "user1"}
    with TestClient(app, base_url="http://10.0.0.222:18080") as client:
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": None},
        )
        assert created.status_code == 200, created.text
        state = service.browser._read_state("user1")
        port = state["port"]
        expected_authorization = _basic_auth_header(state["selkies_password"])
        upstream_url = f"http://127.0.0.1:{port}{SELKIES_CORE_JS_PATH}"
        with respx.mock(assert_all_called=False) as mock:
            upstream = mock.get(upstream_url).mock(
                return_value=httpx.Response(
                    200,
                    text=_REAL_SELKIES_PREFLIGHT_SNIPPET,
                    headers={
                        "content-type": "application/javascript",
                        "etag": '"selkies-v1"',
                        "cache-control": "max-age=3600",
                    },
                )
            )
            response = client.get(
                SELKIES_CORE_JS_PATH,
                headers={
                    **headers,
                    "Origin": "http://10.0.0.222:18080",
                    "If-None-Match": '"old-etag"',
                    "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT",
                },
            )
            assert response.status_code == 200
            assert "falling back to jpeg encoder" in response.text
            assert "FATAL: Not in a secure context" not in response.text
            assert response.headers.get("etag") is None
            assert response.headers["cache-control"] == "no-cache"
            assert int(response.headers["content-length"]) == len(response.content)
            sent = upstream.calls.last.request
            assert sent.headers.get("if-none-match") is None
            assert sent.headers.get("if-modified-since") is None
            assert sent.headers.get("accept-encoding") == "identity"
            assert sent.headers.get("authorization") == expected_authorization
            assert "cookie" not in sent.headers

        # 正则未命中（上游改版）：告警并原样返回，不损坏 JS。
        with respx.mock(assert_all_called=False) as mock:
            mock.get(upstream_url).mock(
                return_value=httpx.Response(
                    200,
                    text="console.log('future-selkies');",
                    headers={"content-type": "application/javascript"},
                )
            )
            with caplog.at_level(
                logging.WARNING, logger="agent_bridge.api.workspace_browser_proxy"
            ):
                passthrough = client.get(
                    SELKIES_CORE_JS_PATH,
                    headers={**headers, "Origin": "http://10.0.0.222:18080"},
                )
            assert passthrough.status_code == 200
            assert passthrough.text == "console.log('future-selkies');"
            assert any("未匹配安全上下文预检结构" in r.getMessage() for r in caplog.records)

    # HTTPS 模式（含 HTTPS 反代后 scope.scheme=https）原样透传，不触发改写。
    with TestClient(app, base_url="https://testserver") as client:
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": None},
        )
        assert created.status_code == 200, created.text
        state = service.browser._read_state("user1")
        upstream_url = f"http://127.0.0.1:{state['port']}{SELKIES_CORE_JS_PATH}"
        with respx.mock(assert_all_called=False) as mock:
            mock.get(upstream_url).mock(
                return_value=httpx.Response(
                    200,
                    text=_REAL_SELKIES_PREFLIGHT_SNIPPET,
                    headers={
                        "content-type": "application/javascript",
                        "etag": '"selkies-v1"',
                    },
                )
            )
            response = client.get(
                SELKIES_CORE_JS_PATH,
                headers={**headers, "Origin": "https://testserver"},
            )
            assert response.status_code == 200
            assert response.text == _REAL_SELKIES_PREFLIGHT_SNIPPET
            assert response.headers.get("etag") == '"selkies-v1"'


def test_browser_proxy_selkies_core_js_error_and_passthrough_branches(
    browser_app, caplog
) -> None:
    app, service, _docker, _home = browser_app
    headers = {"X-Agent-Bridge-User": "user1"}
    with TestClient(app, base_url="http://10.0.0.222:18080") as client:
        created = client.post(
            "/api/v1/agent-workspace/browser/session",
            headers=headers,
            json={"agent": "dsh", "scope": "personal", "profile_key": None},
        )
        assert created.status_code == 200, created.text
        state = service.browser._read_state("user1")
        upstream_url = f"http://127.0.0.1:{state['port']}{SELKIES_CORE_JS_PATH}"
        request_headers = {**headers, "Origin": "http://10.0.0.222:18080"}

        # 非 200（例如上游缺失/错误）：不改写响应体，仍去缓存校验并重算长度。
        with respx.mock(assert_all_called=False) as mock:
            mock.get(upstream_url).mock(
                return_value=httpx.Response(
                    404,
                    text="not found",
                    headers={"content-type": "text/plain", "etag": '"missing"'},
                )
            )
            not_found = client.get(SELKIES_CORE_JS_PATH, headers=request_headers)
            assert not_found.status_code == 404
            assert not_found.text == "not found"
            assert not_found.headers.get("etag") is None
            assert not_found.headers["cache-control"] == "no-cache"
            assert int(not_found.headers["content-length"]) == len(b"not found")

        # 非 UTF-8 响应体：记录 warning 并原样返回原始字节，不损坏内容。
        with respx.mock(assert_all_called=False) as mock:
            raw = b"\xff\xfeconsole.log('non-utf8')"
            mock.get(upstream_url).mock(
                return_value=httpx.Response(
                    200,
                    content=raw,
                    headers={
                        "content-type": "application/javascript",
                        "etag": '"raw"',
                    },
                )
            )
            with caplog.at_level(
                logging.WARNING, logger="agent_bridge.api.workspace_browser_proxy"
            ):
                passthrough = client.get(SELKIES_CORE_JS_PATH, headers=request_headers)
            assert passthrough.status_code == 200
            assert passthrough.content == raw
            assert passthrough.headers.get("etag") is None
            assert passthrough.headers["cache-control"] == "no-cache"
            assert any("不是 UTF-8" in r.getMessage() for r in caplog.records)

        # 上游连接异常：返回明确 502，不抛未处理异常。
        with respx.mock(assert_all_called=False) as mock:
            mock.get(upstream_url).mock(side_effect=httpx.ConnectError("boom"))
            failed = client.get(SELKIES_CORE_JS_PATH, headers=request_headers)
            assert failed.status_code == 502
            assert "remote browser proxy failed" in failed.text


def test_chromium_insecure_origin_and_launch_args(caplog) -> None:
    assert (
        chromium_insecure_secure_origin("http://host.docker.internal:8765")
        == "http://host.docker.internal:8765"
    )
    assert (
        chromium_insecure_secure_origin("http://10.0.0.222:8765/agent-browser/")
        == "http://10.0.0.222:8765"
    )
    # 合法非回环 IPv6 字面量按纯 origin 重建（保留 [ipv6] 结构）。
    assert (
        chromium_insecure_secure_origin("http://[2001:db8::1]:8765/agent-browser/")
        == "http://[2001:db8::1]:8765"
    )
    # 原生安全上下文（回环/HTTPS）不追加；空白/凭据/非法 IPv6/逗号/控制字符/
    # shell 特殊字符地址一律拒绝，防止参数拆分、多 origin 注入或崩溃。
    for value in (
        "http://localhost:8765",
        "http://127.0.0.1:8765",
        "http://[::1]:8765",
        "https://host.docker.internal:8765",
        "",
        "http://bad host:8765",
        "http://user:pass@host.docker.internal:8765",
        "http://[::gg]:8765",
        "http://[2001:db8::1:8765",
        "http://host,other:8765",
        "http://host*:8765",
        "http://host;rm:8765",
        "http://host\x00:8765",
        "http://host\n:8765",
    ):
        assert chromium_insecure_secure_origin(value) is None, value
    assert any(
        "跳过 Chromium 不安全来源放行参数" in r.getMessage() for r in caplog.records
    )
    args = chromium_launch_args(
        "http://host.docker.internal:8765/agent-browser/bootstrap?ticket=t",
        insecure_origin="http://host.docker.internal:8765",
    )
    assert args[-1] == (
        BROWSER_CHROMIUM_APP_FLAG
        + "http://host.docker.internal:8765/agent-browser/bootstrap?ticket=t"
    )
    assert f"{CHROME_INSECURE_ORIGIN_FLAG}=http://host.docker.internal:8765" in args
    assert not any(token.startswith(CHROME_SPKI_FLAG) for token in args)
    https_args = chromium_launch_args(
        "https://host.docker.internal:8765/agent-browser/bootstrap?ticket=t",
        chrome_spki="spki-value",
    )
    assert f"{CHROME_SPKI_FLAG}=spki-value" in https_args
    assert not any(token.startswith(CHROME_INSECURE_ORIGIN_FLAG) for token in https_args)


def test_http_mode_chrome_cli_and_target_switch_use_insecure_origin_flag(
    service, linux_home
) -> None:
    _configure(service, home=linux_home)
    docker = _install_fakes(service, home=linux_home)
    session = service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="dsh",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert session["status"] == "running"
    args = docker.runs[0]["args"]
    assert _env_value(args, "SELKIES_AUDIO_ENABLED") in {"false", "false|locked"}
    chrome_cli = _env_value(args, "CHROME_CLI")
    parts = chrome_cli.split(" ")
    assert f"{CHROME_INSECURE_ORIGIN_FLAG}=http://host.docker.internal:8765" in parts
    assert not any(token.startswith(CHROME_SPKI_FLAG) for token in parts)
    # 切换目标复用容器时 open_url 同样携带该参数。
    service.browser.ensure_session(
        "user1",
        user_name="用户一",
        agent="pi",
        scope="personal",
        profile_key=None,
        target_path="/agent-workspace-pi/",
        runtime_started_at="2026-12-22T00:00:00+00:00",
    )
    assert docker.open_url_calls
    assert docker.open_url_calls[-1]["insecure_origin"] == "http://host.docker.internal:8765"
    assert docker.open_url_calls[-1]["chrome_spki"] is None


def test_http_mode_loopback_internal_base_does_not_add_insecure_origin_flag(
    service, linux_home
) -> None:
    _configure(service, home=linux_home)
    for value in ("http://127.0.0.1:8765", "http://localhost:8765"):
        service.dsh_configs.save_runtime_config(
            "root",
            web_command="dsh web {patch} --host 127.0.0.1 --port {port} --no-open",
            idle_timeout_minutes=120,
            base_url="http://model.internal/v1",
            available_models=["gpt-x"],
            browser_internal_base_url=value,
        )
        docker = _install_fakes(service, home=linux_home)
        service.browser.ensure_session(
            "user1",
            user_name="用户一",
            agent="dsh",
            scope="personal",
            profile_key=None,
            target_path="/agent-workspace/",
        )
        chrome_cli = _env_value(docker.runs[-1]["args"], "CHROME_CLI")
        assert CHROME_INSECURE_ORIGIN_FLAG not in chrome_cli, value


def test_config_digest_tracks_browser_stream_env_and_insecure_origin(
    service, linux_home, monkeypatch
) -> None:
    from agent_bridge.agent_workspace import browser_service as browser_module

    _configure(service, home=linux_home)
    config = service.browser._config()
    download = browser_download_dir(linux_home, "user1")
    base = service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        insecure_origin="http://host.docker.internal:8765",
        download_dir=download,
    )
    # 切换 http/https 或修改 internal_base_url 导致不安全来源放行参数变化 → digest 变化。
    assert base != service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        insecure_origin=None,
        download_dir=download,
    )
    assert base != service.browser._config_digest(
        config,
        "http://10.0.0.222:8765",
        None,
        insecure_origin="http://10.0.0.222:8765",
        download_dir=download,
    )
    # 音频等流参数纳入 digest，升级后旧容器自动重建一次。
    monkeypatch.setattr(
        browser_module,
        "BROWSER_STREAM_ENV",
        tuple(
            (name, "true|locked" if name == "SELKIES_AUDIO_ENABLED" else value)
            for name, value in browser_module.BROWSER_STREAM_ENV
        ),
    )
    changed = service.browser._config_digest(
        config,
        "http://host.docker.internal:8765",
        None,
        insecure_origin="http://host.docker.internal:8765",
        download_dir=download,
    )
    assert changed != base
