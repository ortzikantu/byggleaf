"""构建互斥标记：独占创建、并发拒绝与异常遗留恢复。"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from byggleaf.core.lock import (
    EMPTY_MARKER_GRACE_SECONDS,
    LOCK_FILENAME,
    BuildLockError,
    build_lock,
    process_exists,
)


class BuildLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.path = self.root / LOCK_FILENAME

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def write_marker(
        self,
        *,
        pid: int | None,
        token: str = "held-by-test",
        host: str | None = None,
        age_seconds: float = 0.0,
    ) -> Path:
        payload = {"token": token, "pid": pid}
        if pid is not None:
            payload["pid"] = pid
        payload["host"] = host if host is not None else socket.gethostname()
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(self.path, (old, old))
        return self.path

    def test_lock_is_created_while_held_and_removed_afterwards(self) -> None:
        with build_lock(self.root):
            self.assertTrue(self.path.is_file())
            marker = json.loads(self.path.read_text(encoding="utf-8"))
            self.assertEqual(marker["pid"], os.getpid())
            self.assertEqual(marker["host"], socket.gethostname())
        self.assertFalse(self.path.exists())

    def test_second_build_in_the_same_process_is_refused(self) -> None:
        with build_lock(self.root):
            with self.assertRaisesRegex(BuildLockError, "another build"):
                with build_lock(self.root):
                    pass
        self.assertFalse(self.path.exists())

    def test_live_marker_from_another_process_is_refused(self) -> None:
        self.write_marker(pid=424242)
        with mock.patch(
            "byggleaf.core.lock.process_exists", return_value=True
        ):
            with self.assertRaisesRegex(BuildLockError, "pid 424242"):
                with build_lock(self.root):
                    pass
        self.assertTrue(self.path.exists())

    def test_marker_from_a_dead_process_is_taken_over(self) -> None:
        self.write_marker(pid=999999)
        with mock.patch(
            "byggleaf.core.lock.process_exists", return_value=False
        ):
            with build_lock(self.root):
                self.assertTrue(self.path.is_file())
        self.assertFalse(self.path.exists())

    def test_remote_host_marker_is_never_stolen(self) -> None:
        self.write_marker(pid=999999, host="another-machine")
        with mock.patch(
            "byggleaf.core.lock.process_exists", return_value=False
        ):
            with self.assertRaisesRegex(BuildLockError, "another build"):
                with build_lock(self.root):
                    pass
        self.assertTrue(self.path.exists())

    def test_fresh_empty_marker_gets_a_grace_period(self) -> None:
        self.path.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(BuildLockError, "another build"):
            with build_lock(self.root):
                pass
        self.assertTrue(self.path.exists())

    def test_old_empty_marker_is_recovered(self) -> None:
        self.path.write_text("", encoding="utf-8")
        old = time.time() - EMPTY_MARKER_GRACE_SECONDS - 1
        os.utime(self.path, (old, old))
        with build_lock(self.root):
            self.assertIn(str(os.getpid()), self.path.read_text(encoding="utf-8"))
        self.assertFalse(self.path.exists())

    def test_marker_is_removed_when_the_build_raises(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with build_lock(self.root):
                raise RuntimeError("boom")
        self.assertFalse(self.path.exists())

    def test_marker_is_removed_on_keyboard_interrupt(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            with build_lock(self.root):
                raise KeyboardInterrupt
        self.assertFalse(self.path.exists())

    def test_marker_write_failure_leaves_no_lock(self) -> None:
        with mock.patch(
            "byggleaf.core.lock.os.write", side_effect=OSError("disk full")
        ):
            with self.assertRaisesRegex(BuildLockError, "cannot write"):
                with build_lock(self.root):
                    pass
        self.assertFalse(self.path.exists())

    def test_release_keeps_a_marker_that_was_replaced(self) -> None:
        with build_lock(self.root):
            self.path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "token": "someone-else",
                        "host": socket.gethostname(),
                    }
                ),
                encoding="utf-8",
            )
        self.assertTrue(self.path.exists())

    def test_process_exists_recognises_the_current_process(self) -> None:
        self.assertTrue(process_exists(os.getpid()))
        self.assertFalse(process_exists(0))
        self.assertFalse(process_exists(-1))

    def test_unreadable_marker_is_treated_as_active(self) -> None:
        self.path.mkdir()
        with self.assertRaisesRegex(BuildLockError, "another build"):
            with build_lock(self.root):
                pass


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
