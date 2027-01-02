"""Kettu 工作台受管目录的安全创建与文件读写。

Kettu 的运行目录位于目标 Linux 用户的 home 下，该目录树由用户可写，可能被预置
软链或伪造目录。本模块从可信 ``identity.home`` 起（文件读写则从 ``/`` 起）以
目录文件描述符 + ``O_NOFOLLOW`` 逐段打开/创建目录：

- 新建目录才执行目标 uid/gid 归属与 0700 收紧；已存在目录只校验真实目录与归属，
  绝不 ``chown``/``chmod`` 非平台新建或软链指向的目录；
- 文件读写始终经目录 fd 与 ``O_NOFOLLOW``，拒绝任一路径段软链、非普通文件与
  越界路径；
- JSON 读取区分“文件不存在”与“损坏/不可读”：后者抛 ``ValidationError``，禁止
  调用方把损坏配置当作空配置覆盖。
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any, Iterator

from agent_bridge.core.domain import ValidationError

MAX_MANAGED_JSON_BYTES = 4 * 1024 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _split_absolute(path: Path) -> list[str]:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValidationError(f"Kettu 受管路径必须是绝对路径：{path}")
    parts = candidate.parts
    if not parts or parts[0] != os.sep:
        raise ValidationError(f"Kettu 受管路径不合法：{path}")
    segments: list[str] = []
    for part in parts[1:]:
        if part in {"", ".", ".."} or "/" in part or "\\" in part:
            raise ValidationError(f"Kettu 受管路径含非法路径段：{path}")
        segments.append(part)
    return segments


def _close_quietly(fd: int | None) -> None:
    if fd is None or fd < 0:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _open_root() -> int:
    return os.open(os.sep, _DIR_FLAGS | _NOFOLLOW)


def _open_child_dir(
    parent_fd: int,
    name: str,
    *,
    create: bool,
    uid: int | None,
    gid: int | None,
    label: str,
) -> tuple[int, bool]:
    """打开直接子目录；拒绝软链与非目录，只在新建时设置归属与 0700。"""
    created = False
    try:
        fd = os.open(name, _DIR_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            created = False
        except OSError as exc:
            raise ValidationError(f"无法创建{label}目录 {name}：{exc.strerror or exc}") from exc
        try:
            fd = os.open(name, _DIR_FLAGS | _NOFOLLOW, dir_fd=parent_fd)
        except FileNotFoundError as exc:
            raise ValidationError(f"{label}目录创建后无法打开：{name}") from exc
        except OSError as exc:
            raise ValidationError(f"{label}目录不是可用的真实目录（疑似软链）：{name}") from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValidationError(f"{label}路径包含软链或非目录段：{name}") from exc
        raise ValidationError(f"无法打开{label}目录 {name}：{exc.strerror or exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValidationError(f"{label}路径不是目录：{name}")
        if created:
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValidationError(f"{label}目录创建时发生变化：{name}")
            if os.geteuid() == 0 and uid is not None and gid is not None:
                try:
                    os.fchown(fd, uid, gid)
                except OSError as exc:
                    raise ValidationError(f"无法设置{label}目录归属 {name}：{exc.strerror or exc}") from exc
        elif uid is not None and info.st_uid != uid:
            raise ValidationError(f"{label}目录归属不符（期望 uid={uid}，实际 uid={info.st_uid}）：{name}")
    except Exception:
        _close_quietly(fd)
        raise
    return fd, created


def _open_existing_dir_abs(path: Path, *, label: str) -> int:
    """从 / 起逐段无软链打开已存在的绝对目录；不存在抛 FileNotFoundError。"""
    segments = _split_absolute(path)
    fd = _open_root()
    try:
        for segment in segments:
            next_fd, _ = _open_child_dir(fd, segment, create=False, uid=None, gid=None, label=label)
            _close_quietly(fd)
            fd = next_fd
        return fd
    except Exception:
        _close_quietly(fd)
        raise


@contextlib.contextmanager
def open_managed_dir(config_dir: Path, *, uid: int | None = None, label: str = "Kettu 配置") -> Iterator[int]:
    """打开受管 config_dir；逐段拒软链并校验最终目录归属。"""
    fd = _open_existing_dir_abs(config_dir, label=label)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ValidationError(f"{label}不是目录：{config_dir}")
        if uid is not None and info.st_uid != uid:
            raise ValidationError(f"{label}目录归属不符（期望 uid={uid}，实际 uid={info.st_uid}）：{config_dir}")
        yield fd
    finally:
        _close_quietly(fd)


def ensure_dir_chain(
    root_home: Path,
    segments: tuple[str, ...],
    *,
    uid: int,
    gid: int,
    label: str = "Kettu 配置",
) -> Path:
    """从可信 home 起逐段创建/打开目录；已有目录不 chown/chmod。"""
    home_fd = _open_existing_dir_abs(Path(root_home), label=f"{label} home")
    try:
        home_info = os.fstat(home_fd)
        if not stat.S_ISDIR(home_info.st_mode):
            raise ValidationError(f"{label} home 不是目录：{root_home}")
        if home_info.st_uid != uid:
            raise ValidationError(f"{label} home 归属不符（期望 uid={uid}，实际 uid={home_info.st_uid}）：{root_home}")
        current_fd = home_fd
        home_fd = -1
        try:
            for segment in segments:
                if segment in {"", ".", ".."} or "/" in segment or "\\" in segment:
                    raise ValidationError(f"{label}目录段不合法：{segment!r}")
                next_fd, _ = _open_child_dir(
                    current_fd,
                    segment,
                    create=True,
                    uid=uid,
                    gid=gid,
                    label=label,
                )
                _close_quietly(current_fd)
                current_fd = next_fd
            if os.fstat(current_fd).st_mode & 0o077:
                raise ValidationError(f"{label}数据目录权限过宽，请将权限设为 0700")
            return Path(root_home).joinpath(*segments)
        finally:
            _close_quietly(current_fd)
    finally:
        _close_quietly(home_fd)


def _open_relative_subdirs(
    base_fd: int,
    dirs: tuple[str, ...],
    *,
    uid: int | None,
    create: bool,
    label: str,
    gid: int | None = None,
) -> int:
    current_fd = os.dup(base_fd)
    if hasattr(os, "set_inheritable"):
        os.set_inheritable(current_fd, False)
    try:
        for segment in dirs:
            if segment in {"", ".", ".."} or "/" in segment or "\\" in segment:
                raise ValidationError(f"{label}相对路径段不合法：{segment!r}")
            next_fd, _ = _open_child_dir(
                current_fd,
                segment,
                create=create,
                uid=uid,
                gid=gid,
                label=label,
            )
            _close_quietly(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        _close_quietly(current_fd)
        raise


def read_text_file(
    config_dir: Path,
    relative: tuple[str, ...],
    *,
    uid: int | None,
    label: str,
) -> str | None:
    """安全读取受管文本；文件不存在返回 None，损坏/不可读抛 ValidationError。"""
    if not relative:
        raise ValidationError(f"{label}相对路径不能为空")
    *dirs, filename = relative
    if filename in {"", ".", ".."} or "/" in filename or "\\" in filename:
        raise ValidationError(f"{label}文件名不合法：{filename!r}")
    try:
        config_fd = _open_existing_dir_abs(Path(config_dir), label=label)
    except FileNotFoundError:
        return None
    except ValidationError:
        raise
    try:
        info = os.fstat(config_fd)
        if uid is not None and info.st_uid != uid:
            raise ValidationError(f"{label}目录归属不符（期望 uid={uid}，实际 uid={info.st_uid}）：{config_dir}")
        try:
            dir_fd = _open_relative_subdirs(config_fd, tuple(dirs), uid=uid, create=False, label=label)
        except FileNotFoundError:
            return None
        try:
            try:
                file_fd = os.open(
                    filename,
                    os.O_RDONLY | _NOFOLLOW | _CLOEXEC | os.O_NONBLOCK,
                    dir_fd=dir_fd,
                )
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise ValidationError(
                    f"{label}无法安全打开（疑似软链或权限不足）：{filename}（{exc.strerror or exc}）"
                ) from exc
            try:
                file_info = os.fstat(file_fd)
                if not stat.S_ISREG(file_info.st_mode) or file_info.st_nlink != 1:
                    raise ValidationError(f"{label}不是普通文件：{filename}")
                if uid is not None and file_info.st_uid != uid:
                    raise ValidationError(
                        f"{label}文件归属不符（期望 uid={uid}，实际 uid={file_info.st_uid}）：{filename}"
                    )
                if file_info.st_size > MAX_MANAGED_JSON_BYTES:
                    raise ValidationError(f"{label}文件过大：{filename}")
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(file_fd, 65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_MANAGED_JSON_BYTES:
                        raise ValidationError(f"{label}文件过大：{filename}")
                    chunks.append(chunk)
            finally:
                _close_quietly(file_fd)
        finally:
            _close_quietly(dir_fd)
    finally:
        _close_quietly(config_fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(f"{label}不是合法 UTF-8：{filename}") from exc


def read_json_file(config_dir, relative, *, uid, label) -> dict[str, Any] | None:
    text = read_text_file(config_dir, relative, uid=uid, label=label)
    if text is None:
        return None
    filename = relative[-1]
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValidationError(f"{label}不是合法 JSON：{filename}") from exc
    if not isinstance(parsed, dict):
        raise ValidationError(f"{label}必须是 JSON 对象：{filename}")
    return parsed


def write_json_file(
    config_dir: Path,
    relative: tuple[str, ...],
    payload: dict[str, Any],
    *,
    uid: int,
    gid: int,
    label: str,
    create_parents: bool = False,
) -> None:
    write_text_file(config_dir, relative, json.dumps(payload, ensure_ascii=False, indent=2),
                    uid=uid, gid=gid, label=label, create_parents=create_parents)


def write_text_file(config_dir, relative, text, *, uid, gid, label, create_parents=False):
    """以目录 fd + 随机临时文件原子写入受管文本（0600），拒绝软链落点。"""
    if not relative:
        raise ValidationError(f"{label}相对路径不能为空")
    *dirs, filename = relative
    if filename in {"", ".", ".."} or "/" in filename or "\\" in filename:
        raise ValidationError(f"{label}文件名不合法：{filename!r}")
    with open_managed_dir(config_dir, uid=uid, label=label) as config_fd:
        try:
            dir_fd = _open_relative_subdirs(
                config_fd,
                tuple(dirs),
                uid=uid,
                create=create_parents,
                gid=gid,
                label=label,
            )
        except FileNotFoundError as exc:
            raise ValidationError(f"{label}父目录不存在：{filename}") from exc
        try:
            try:
                existing = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            except OSError as exc:
                raise ValidationError(f"{label}无法检查落点：{filename}") from exc
            if existing is not None:
                if stat.S_ISLNK(existing.st_mode):
                    raise ValidationError(f"{label}不能是软链：{filename}")
                if not stat.S_ISREG(existing.st_mode):
                    raise ValidationError(f"{label}落点不是普通文件：{filename}")
                if existing.st_uid != uid or existing.st_nlink != 1:
                    raise ValidationError(f"{label}文件归属或链接数异常")
            tmp_name = f".{filename}.agent-bridge-{secrets.token_hex(8)}.tmp"
            tmp_fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC,
                0o600,
                dir_fd=dir_fd,
            )
            try:
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                    tmp_fd = -1
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.fchmod(handle.fileno(), 0o600)
                    if os.geteuid() == 0:
                        try:
                            os.fchown(handle.fileno(), uid, gid)
                        except OSError as exc:
                            raise ValidationError(f"{label}无法设置文件归属：{exc.strerror or exc}") from exc
                    written = os.fstat(handle.fileno())
                if not os.path.samestat(written, os.stat(tmp_name, dir_fd=dir_fd, follow_symlinks=False)):
                    raise ValidationError(f"{label}临时文件已被替换")
                try:
                    current = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    current = None
                if current != existing:
                    raise ValidationError(f"{label}写入期间落点已变更")
                os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except Exception:
                if tmp_fd >= 0:
                    _close_quietly(tmp_fd)
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
        finally:
            _close_quietly(dir_fd)


def remove_relative_file(
    config_dir: Path,
    relative: tuple[str, ...],
    *,
    uid: int | None,
    label: str,
) -> bool:
    """经目录 fd 删除受管文件，拒绝软链和非预期属主。"""
    *dirs, filename = relative
    if filename in {"", ".", ".."} or "/" in filename or "\\" in filename:
        raise ValidationError(f"{label}文件名不合法")
    try:
        config_fd = _open_existing_dir_abs(Path(config_dir), label=label)
    except FileNotFoundError:
        return False
    try:
        if uid is not None and os.fstat(config_fd).st_uid != uid:
            raise ValidationError(f"{label}目录归属不符")
        try:
            dir_fd = _open_relative_subdirs(config_fd, tuple(dirs), uid=uid, create=False, label=label)
        except FileNotFoundError:
            return False
        try:
            try:
                info = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (uid is not None and info.st_uid != uid):
                    raise ValidationError(f"{label}拒绝删除非受管文件或软链")
                os.unlink(filename, dir_fd=dir_fd)
                return True
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise ValidationError(f"{label}删除失败：{filename}（{exc.strerror or exc}）") from exc
        finally:
            _close_quietly(dir_fd)
    finally:
        _close_quietly(config_fd)


def write_ca_bundle(path: Path, text: str, *, uid: int, gid: int) -> None:
    write_text_file(path.parent, (path.name,), text, uid=uid, gid=gid, label="Kettu CA 证书包")


def remove_tree(config_dir: Path, relative: tuple[str, ...], *, uid: int) -> None:
    """只回收临时 capability 树。遇到软链、异常归属或并发换目录立即中止。"""
    label = "Kettu 能力目录"

    def visit(parent, name):
        child, _ = _open_child_dir(parent, name, create=False, uid=uid, gid=None, label=label)
        try:
            for item in os.listdir(child):
                info = os.stat(item, dir_fd=child, follow_symlinks=False)
                if info.st_uid != uid:
                    raise ValidationError(f"{label}归属异常")
                if stat.S_ISDIR(info.st_mode):
                    visit(child, item)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    os.unlink(item, dir_fd=child)
                else:
                    raise ValidationError(f"{label}含软链或非普通文件")
            if not os.path.samestat(os.fstat(child), os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise ValidationError(f"{label}已被替换")
            os.rmdir(name, dir_fd=parent)
        finally:
            os.close(child)

    with open_managed_dir(config_dir, uid=uid) as base:
        try:
            parent = _open_relative_subdirs(base, relative[:-1], uid=uid, create=False, label=label)
        except FileNotFoundError:
            return
        try:
            name = relative[-1]
            if name in {"", ".", ".."} or "/" in name:
                raise ValidationError(f"{label}目录名不合法")
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            visit(parent, name)
        finally:
            os.close(parent)
