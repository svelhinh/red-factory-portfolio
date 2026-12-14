import os
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from factory_core.workspace_lease import (
    WorkspaceLeaseError,
    _lock_dir,
    _runtime_path_within_root,
    path_is_under_runtime_root,
)


class TestWorkspaceLeasePathContainment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.factory = Path(self.tmp) / ".factory"
        self.factory.mkdir()
        self.root = (self.factory / "runtime" / "workspace-leases").resolve()
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_normal_lock_path_under_root(self) -> None:
        lock = _lock_dir(self.factory, "lease-abc123")
        self.assertTrue(path_is_under_runtime_root(self.root, lock))

    def test_different_windows_casing(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows casing test")
        upper_root = Path(str(self.root).upper())
        lock = self.root / "locks" / "lease-abc"
        self.assertTrue(path_is_under_runtime_root(upper_root, lock))

    def test_extended_length_prefix_equivalent(self) -> None:
        if os.name != "nt":
            self.skipTest("extended-length path test")
        normal = str(self.root / "locks" / "lease-x")
        extended = "\\\\?\\" + os.path.abspath(normal)
        self.assertTrue(
            path_is_under_runtime_root(self.root, Path(extended)),
        )

    def test_absolute_path_outside_root_rejected(self) -> None:
        outside = Path(self.tmp) / "outside"
        outside.mkdir()
        self.assertFalse(path_is_under_runtime_root(self.root, outside))

    def test_parent_traversal_rejected(self) -> None:
        evil = self.root / "locks" / ".." / ".." / "evil"
        with self.assertRaises(WorkspaceLeaseError):
            _runtime_path_within_root(self.root, evil, error_label="lock")

    def test_other_drive_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("drive-letter test requires Windows")
        locks = {f"{d}:\\" for d in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
        locks.discard(f"{self.root.drive}\\")
        if not locks:
            self.skipTest("no alternate drive letter available")
        other = Path(next(iter(locks)) + "temp-lease-lock")
        self.assertFalse(path_is_under_runtime_root(self.root, other))

    def test_symlink_redirect_rejected(self) -> None:
        outbound = Path(self.tmp) / "outbound"
        outbound.mkdir()
        link_parent = self.root / "locks"
        link_parent.parent.mkdir(parents=True, exist_ok=True)
        try:
            link_parent.symlink_to(outbound, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"cannot create directory symlink: {exc}")
        candidate = link_parent / "lease-redirected"
        with self.assertRaises(WorkspaceLeaseError):
            _runtime_path_within_root(self.root, candidate, error_label="lock")


if __name__ == "__main__":
    unittest.main()
