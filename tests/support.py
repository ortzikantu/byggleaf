"""测试辅助：只在当前主机真的能创建符号链接时才运行相关用例。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path


def symlinks_supported() -> bool:
    try:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.mkdir()
            link = Path(directory) / "link"
            link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        return False
    return True


requires_symlinks = unittest.skipUnless(
    symlinks_supported(),
    "symbolic link creation is not permitted on this host",
)
