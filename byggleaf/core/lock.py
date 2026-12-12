"""构建互斥标记。

同一工作区同时跑两次构建会互相覆盖 staging 与 ``public/``，所以构建开始
时必须先拿到一把"锁"。锁是一个用 ``O_CREAT | O_EXCL`` 独占创建的标记文件：
创建成功就证明没有别的构建正在运行，检测与占用是同一个原子操作，不存在
先检查再创建的竞态。

标记里写入 PID、主机名与随机令牌。构建结束（无论成功、失败还是 Ctrl+C）
都会在 ``finally`` 中删除；进程被强杀留下的标记由下一次构建识别：同一台
机器上 PID 已不存在就视为过期并接管。无法解析或刚创建还没写完内容的标记
会保留一小段宽限期，避免误删另一个进程正在写的锁。
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

#: 放在项目根目录；刻意避开 ``.byggleaf-build-*`` staging 前缀，
#: 构建恢复逻辑不会把它当临时目录清掉。
LOCK_FILENAME = ".byggleaf-build.lock"

#: 空标记（创建后还没来得及写入）的宽限期。
EMPTY_MARKER_GRACE_SECONDS = 60.0

#: Windows 的 STILL_ACTIVE 退出码。
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_ACCESS_DENIED = 5


class BuildLockError(RuntimeError):
    """已有构建正在运行，或锁标记无法安全创建。"""


@dataclass(frozen=True, slots=True)
class _Marker:
    """锁标记的可读内容；无法解析时字段为空。"""

    pid: int | None
    token: str | None
    host: str | None
    mtime: float

    @property
    def fingerprint(self) -> tuple[float, int | None]:
        return (self.mtime, self.pid)


def _read_marker(path: Path) -> _Marker | None:
    """读取标记；文件不存在返回 ``None``，损坏时返回空字段。"""

    try:
        stat = path.stat()
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return _Marker(pid=None, token=None, host=None, mtime=-1.0)

    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return _Marker(pid=None, token=None, host=None, mtime=stat.st_mtime)

    if not isinstance(data, dict):
        return _Marker(pid=None, token=None, host=None, mtime=stat.st_mtime)

    raw_pid = data.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
    raw_token = data.get("token")
    token = raw_token if isinstance(raw_token, str) and raw_token else None
    raw_host = data.get("host")
    host = raw_host if isinstance(raw_host, str) and raw_host else None
    return _Marker(pid=pid, token=token, host=host, mtime=stat.st_mtime)


def _windows_process_exists(pid: int) -> bool:
    """用 Win32 API 查询 PID；权限不足时保守地当作仍存活。"""

    import ctypes

    win_dll = getattr(ctypes, "WinDLL")  # noqa: B009 - Windows-only attribute
    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_ulong,
    ]
    kernel32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return (
            getattr(ctypes, "get_last_error")()  # noqa: B009 - Windows-only
            == _ERROR_ACCESS_DENIED
        )
    try:
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def process_exists(pid: int) -> bool:
    """判断 PID 是否仍存活；用于识别异常退出遗留的标记。"""

    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _windows_process_exists(pid)
        except Exception:
            # 查询失败不应误判成"没有构建"；宁可让用户看到并发提示。
            return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _marker_is_stale(marker: _Marker, *, now: float) -> bool:
    """只有能证明持有者已消失时才算过期。"""

    if marker.pid is None:
        # 可能是别的进程刚创建、还没写入内容；给一个宽限期。
        return marker.mtime >= 0 and now - marker.mtime > EMPTY_MARKER_GRACE_SECONDS
    if marker.host and marker.host != socket.gethostname():
        # 网络盘上的另一台机器无法查询 PID；保守地认为构建仍在进行。
        return False
    return not process_exists(marker.pid)


def _remove_stale_marker(path: Path, marker: _Marker) -> bool:
    """在确认标记未被替换后删除它；返回是否真的删掉了。"""

    current = _read_marker(path)
    if current is None:
        return True
    if current.fingerprint != marker.fingerprint:
        return False
    if current.token is not None and current.token != marker.token:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise BuildLockError(f"cannot remove stale build marker {path}: {exc}") from exc
    return True


def _acquire(root: Path) -> tuple[Path, int, str]:
    """独占创建标记；成功时返回路径、文件描述符和令牌。"""

    path = root / LOCK_FILENAME
    token = uuid.uuid4().hex

    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except (FileExistsError, PermissionError) as exc:
            # Windows 对已存在的目录返回 PermissionError，而不是 EEXIST；
            # 只要路径确实存在，就按"已有标记"处理，而不是误报无法创建。
            if not (path.exists() or path.is_symlink()):
                raise BuildLockError(
                    f"cannot create build marker {path}: {exc}"
                ) from exc
            marker = _read_marker(path)
            if marker is None:
                # 刚消失；下一轮会重新尝试独占创建。
                continue
            if not _marker_is_stale(marker, now=time.time()):
                holder = f" (pid {marker.pid})" if marker.pid is not None else ""
                raise BuildLockError(
                    f"another build is already running in {root}{holder}; "
                    f"wait for it to finish, or remove {path} if it is stale"
                ) from None
            if not _remove_stale_marker(path, marker):
                # 标记在判断之后被替换了，说明另一个构建已经接管。
                raise BuildLockError(
                    f"another build is already running in {root}; "
                    f"wait for it to finish, or remove {path} if it is stale"
                ) from None
            continue
        except OSError as exc:
            raise BuildLockError(f"cannot create build marker {path}: {exc}") from exc
        return path, fd, token

    raise BuildLockError(
        f"could not acquire the build marker {path}; "
        "another build may be starting at the same time"
    )


def _release(path: Path, fd: int, token: str) -> None:
    """只删除属于本次构建的标记，绝不误删别人的锁。"""

    try:
        os.close(fd)
    except OSError:
        pass

    marker = _read_marker(path)
    if marker is None or marker.token != token:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        # 构建已经结束；清理锁失败不应把一次成功构建变成失败。
        pass


def _abandon(path: Path, fd: int) -> None:
    """丢弃刚创建但还没成功写入的标记（调用者持有独占所有权）。"""

    try:
        os.close(fd)
    except OSError:
        pass
    try:
        path.unlink()
    except OSError:
        pass


@contextmanager
def build_lock(root: Path) -> Iterator[None]:
    """在 ``root`` 上持有构建锁，离开上下文时释放。"""

    root = Path(root).resolve()
    path, fd, token = _acquire(root)
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "token": token,
            "host": socket.gethostname(),
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        },
        ensure_ascii=False,
    )
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    except OSError as exc:
        _abandon(path, fd)
        raise BuildLockError(f"cannot write build marker {path}: {exc}") from exc

    try:
        yield
    finally:
        _release(path, fd, token)


__all__ = [
    "BuildLockError",
    "EMPTY_MARKER_GRACE_SECONDS",
    "LOCK_FILENAME",
    "build_lock",
    "process_exists",
]
