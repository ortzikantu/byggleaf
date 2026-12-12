"""安全删除生成目录。

``clean`` 刻意比 ``rm -rf`` 窄，只碰 ``public/``，不碰内容、配置和资源；
符号链接只删链接本身、绝不跟随，免得误删项目之外的目录。
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path


class CleanError(RuntimeError):
    """生成目录无法删除。"""


@dataclass(frozen=True, slots=True)
class CleanResult:
    """记录 clean 实际发现了什么、做了什么。"""

    output_dir: Path
    removed: bool
    kind: str


def _is_mount_point(path: Path, root_device: int) -> bool:
    """跨平台判断目录是否挂载点。

    ``os.path.ismount`` 在 POSIX 上比较设备号，在 Windows 上主要识别盘符
    根目录与卷挂载点。再比较 ``st_dev`` 可以补上 Windows 的目录联接/跨卷
    挂载，以及部分 POSIX 系统上 ``ismount`` 识别不了的挂载。
    """

    try:
        if os.path.ismount(path):
            return True
        return path.stat().st_dev != root_device
    except OSError:
        # 无法确认时不要冒险删除；把它当作不可遍历的异常路径。
        return False


def _is_reparse_point(path: Path) -> bool:
    """Windows 目录联接（junction）等重解析点。

    它们不是符号链接，但同样不该被遍历；``shutil.rmtree`` 只删除入口本身。
    """

    try:
        info = path.lstat()
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attributes & reparse_flag)


def _find_nested_mount(output: Path) -> Path | None:
    """在 ``output`` 子树里找第一个挂载点（不含 output 自身）。"""

    try:
        root_device = output.stat().st_dev
    except OSError:
        return None

    def on_error(exc: OSError) -> None:
        raise CleanError(f"cannot inspect {output}: {exc}") from exc

    for current, directories, _ in os.walk(
        output, topdown=True, onerror=on_error, followlinks=False
    ):
        directories.sort()
        keep: list[str] = []
        for name in directories:
            candidate = Path(current) / name
            if candidate.is_symlink():
                # 符号链接只删除链接本身，绝不跟随，也不算挂载点。
                continue
            if _is_reparse_point(candidate):
                # 目录联接同样只删除入口本身。跨卷联接仍算挂载点，必须
                # 拒绝；同卷联接可以安全 unlink。
                if _is_mount_point(candidate, root_device):
                    return candidate
                continue
            if _is_mount_point(candidate, root_device):
                return candidate
            keep.append(name)
        directories[:] = keep
    return None


def clean_output(root: Path) -> CleanResult:
    """删除 ``<root>/public`` 并返回事实结果。

    目标不存在视为成功（幂等）；``public`` 是符号链接时只 unlink、不进入；
    普通目录则递归删除，但自身或任意子目录是挂载点时拒绝清理。
    """

    root = Path(root).resolve()
    output = root / "public"

    if not output.exists() and not output.is_symlink():
        return CleanResult(output_dir=output, removed=False, kind="missing")

    try:
        if output.is_symlink():
            output.unlink()
            kind = "symlink"
        elif output.is_dir():
            if os.path.ismount(output):
                raise CleanError(
                    f"{output} is a mount point; refusing to remove it"
                )
            nested_mount = _find_nested_mount(output)
            if nested_mount is not None:
                relative = nested_mount.relative_to(output).as_posix()
                raise CleanError(
                    f"{output}/{relative} is a mount point; "
                    f"refusing to remove {output}"
                )
            shutil.rmtree(output)
            kind = "directory"
        else:
            # 普通文件与特殊条目直接 unlink，绝不跟随链接
            #（符号链接已在上面的分支处理）。
            output.unlink()
            kind = "file"
    except OSError as exc:
        raise CleanError(f"cannot remove {output}: {exc}") from exc

    return CleanResult(output_dir=output, removed=True, kind=kind)
