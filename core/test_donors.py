"""donor 快照：生成、校验、门禁。使用临时目录，不需要设备。"""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

os.environ["REFRACT_DEVICE"] = "n56"   # 用例按 N56 的版本、分区与白名单写；core 模块导入时就绑定设备，必须在导入前固定，不跟 state/device 走

from core import donors
from patches.device.n56.donor_whitelist import union


FILE_ENTRIES = {
    "System/Library/CoreServices/SystemVersion.plist",
    "System/Library/LaunchDaemons/com.apple.jetsamproperties.N56.plist",
    "System/Library/Frameworks/MediaToolbox.framework/N56",
    "System/Library/PrivateFrameworks/ACTFramework.framework/N56",
    "System/Library/Watchdog/ThermalMonitor.bundle/N56AP.bundle/Info.plist",
    "usr/share/firmware/multitouch/N56.mtprops",
    "usr/sbin/BlueTool",
    "usr/standalone/firmware/sep-firmware.img4",
    "usr/sbin/bluetoothd",
}


def make_tree(root, entries):
    """按白名单生成假 SystemA：单文件条目写文件，目录条目写目录下的一个文件。"""
    for entry in entries:
        full = os.path.join(root, entry)
        if entry in FILE_ENTRIES:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as stream:
                stream.write(("data:" + entry).encode())
        else:
            os.makedirs(full, exist_ok=True)
            with open(os.path.join(full, "file.bin"), "wb") as stream:
                stream.write(("body:" + entry).encode())


class DonorSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="donor-test-")
        self.source = os.path.join(self.tmp, "source")
        self.dest = os.path.join(self.tmp, "state", "donors", "ECID-TEST")
        os.makedirs(self.source)
        make_tree(self.source, union())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_snapshot_contains_every_whitelist_entry_and_verifies(self):
        manifest = donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        self.assertEqual(manifest["build"], "16H88")
        self.assertEqual(donors.verify(self.dest), [])
        recorded = {f["path"] for f in manifest["files"]}
        self.assertTrue(any(p.startswith("usr/share/firmware/wifi/C-4345__s-B1/") for p in recorded))

    def test_missing_entry_refuses_to_write_partial_snapshot(self):
        os.remove(os.path.join(self.source, "usr/sbin/BlueTool"))
        with self.assertRaises(donors.DonorError) as ctx:
            donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        self.assertIn("usr/sbin/BlueTool", str(ctx.exception))
        self.assertFalse(os.path.exists(self.dest))

    def test_tampered_file_fails_verification(self):
        donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        target = os.path.join(self.dest, "usr/sbin/BlueTool")
        with open(target, "wb") as stream:
            stream.write(b"changed")
        problems = donors.verify(self.dest)
        self.assertTrue(any("sha256 不匹配" in p for p in problems))

    def test_gate_blocks_without_snapshot(self):
        with self.assertRaises(donors.DonorError):
            donors.require_ready(self.dest)

    def test_gate_passes_with_verified_snapshot(self):
        donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        manifest = donors.require_ready(self.dest)
        self.assertEqual(manifest["device_id"], "ECID-TEST")

    def test_snapshot_is_not_overwritten(self):
        donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        with self.assertRaises(donors.DonorError):
            donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")

    def test_manifest_lists_whitelist_so_later_versions_can_be_checked(self):
        donors.snapshot_tree(self.source, self.dest, "ECID-TEST", "16H88")
        with open(os.path.join(self.dest, "manifest.json"), encoding="utf-8") as stream:
            data = json.load(stream)
        self.assertEqual(sorted(data["whitelist"]), sorted(union()))

    def test_snapshot_device_stages_in_dest_parent_to_avoid_exdev(self):
        class DummySession:
            def mount(self, *_args, **_kwargs): pass
            def umount(self, *_args, **_kwargs): pass
            def sh(self, *_args, **_kwargs): return b""
            def ssh_argv(self): return ["true"]

        captured = {}
        real_mkdtemp = tempfile.mkdtemp

        def spy_mkdtemp(*args, **kwargs):
            captured["dir"] = kwargs.get("dir")
            return real_mkdtemp(*args, **kwargs)

        with mock.patch("core.donors.tempfile.mkdtemp", side_effect=spy_mkdtemp), \
             mock.patch("core.donors.subprocess.Popen", side_effect=RuntimeError("stop-early")):
            with self.assertRaises(RuntimeError):
                donors.snapshot_device(DummySession(), 1, self.dest, "ECID-TEST", "16H88",
                                       entries=("System/Library/CoreServices/SystemVersion.plist",))
        self.assertEqual(captured["dir"], os.path.dirname(os.path.abspath(self.dest)))


class RefreshFromPrebootTests(unittest.TestCase):
    """原机是 iOS 15 的机型（j81）：SEP 固件在 Preboot，不在 s1；比对个性化文件要从 Preboot 读。"""
    SEP = donors.SEP_FIRMWARE

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="donor-refresh-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dest = os.path.join(self.tmp, "ECID")
        os.makedirs(os.path.join(self.dest, os.path.dirname(self.SEP)))
        with open(os.path.join(self.dest, self.SEP), "wb") as stream:
            stream.write(b"sep-v1")
        import plistlib
        self.version = plistlib.dumps({"ProductBuildVersion": "19H384"})
        patcher = mock.patch.object(donors, "_preboot_slice", return_value=4)
        patcher.start()
        self.addCleanup(patcher.stop)

    HASH = "A" * 40

    def session(self, preboot_sep, build_plist, dirs=None, active=None):
        """dirs：Preboot 下各 manifest 目录里的 SEP 固件（目录名 → 内容）；active：Preboot 根上的 active。"""
        calls = []
        dirs = {self.HASH: preboot_sep} if dirs is None else dirs
        active = self.HASH if active is None else active

        class Session:
            def mount(self, *a, **k): calls.append("mount")
            def umount(self, *a, **k): calls.append("umount")
            def sh(self, cmd, check=True, timeout=120):
                calls.append(cmd)
                if cmd.startswith("cat") and "SystemVersion.plist" in cmd:
                    return build_plist
                if cmd.startswith("for d in /mnt8/[0-9A-F]*"):
                    return "".join(name + "\n" for name in dirs).encode()
                if cmd.startswith("cat /mnt8/active"):
                    return active.encode()
                for name, data in dirs.items():
                    if cmd.startswith(f"cat /mnt8/{name}/"):
                        return data
                return b""                       # s1 上没有 SEP 固件与基带文件
        return Session(), calls

    def test_same_preboot_sep_is_not_stale(self):
        session, calls = self.session(b"sep-v1", self.version)
        with mock.patch.object(donors, "snapshot_device") as snap:
            self.assertFalse(donors.refresh_if_stale(session, 1, self.dest, "ECID", "19H384"))
        snap.assert_not_called()
        self.assertTrue(any("mount_apfs -o ro /dev/disk0s1s4 /mnt8" in c for c in calls))

    def test_changed_preboot_sep_regenerates_snapshot(self):
        session, _ = self.session(b"sep-v2", self.version)
        with mock.patch.object(donors, "snapshot_device") as snap, mock.patch.object(donors.log, "warn"), \
                mock.patch.object(donors.log, "log"):
            self.assertTrue(donors.refresh_if_stale(session, 1, self.dest, "ECID", "19H384"))
        snap.assert_called_once()

    def test_s1_no_longer_native_skips_preboot(self):
        session, calls = self.session(b"sep-v2", b"")       # s1 上读不到原机 SystemVersion
        with mock.patch.object(donors, "snapshot_device") as snap:
            self.assertFalse(donors.refresh_if_stale(session, 1, self.dest, "ECID", "19H384"))
        snap.assert_not_called()
        self.assertFalse(any("/mnt8" in c for c in calls))


class ReadPrebootTests(unittest.TestCase):
    """R-14：残留的 /mnt8 挂载先卸掉；Preboot 有多个 manifest 目录时按 active 选，说不清就报错。"""
    SEP = donors.SEP_FIRMWARE
    OLD, NEW = "1" * 40, "2" * 40

    def session(self, dirs, active=b"", mount_fails=False):
        calls = []

        class Session:
            def sh(self, cmd, check=True, timeout=120):
                calls.append(cmd)
                if "mount_apfs" in cmd and mount_fails:
                    raise SystemExit("mount failed")
                if cmd.startswith("for d in /mnt8/[0-9A-F]*"):
                    return "".join(name + "\n" for name in dirs).encode()
                if cmd.startswith("cat /mnt8/active"):
                    return active
                for name, data in dirs.items():
                    if cmd.startswith(f"cat /mnt8/{name}/"):
                        return data
                return b""
        return Session(), calls

    def test_stale_mount_is_unmounted_before_mount(self):
        session, calls = self.session({self.NEW: b"sep"}, active=self.NEW.encode())
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"sep")
        mount = next(i for i, c in enumerate(calls) if "mount_apfs" in c)
        self.assertTrue(any(c.startswith("/sbin/umount /mnt8") for c in calls[:mount]))
        self.assertTrue(calls[-1].startswith("/sbin/umount /mnt8"))

    def test_mount_failure_still_unmounts(self):
        session, calls = self.session({}, mount_fails=True)
        with self.assertRaises(SystemExit):
            donors._read_preboot(session, 4, self.SEP)
        self.assertTrue(calls[-1].startswith("/sbin/umount /mnt8"))

    def test_active_selects_directory(self):
        session, calls = self.session({self.OLD: b"old", self.NEW: b"new"}, active=self.NEW.encode() + b"\n")
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"new")
        self.assertFalse(any(c.startswith(f"cat /mnt8/{self.OLD}/") for c in calls))

    def test_lowercase_active_is_normalized(self):
        session, _ = self.session({"ABCDEF" + "0" * 34: b"sep"}, active=("abcdef" + "0" * 34).encode())
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"sep")

    def test_single_directory_without_active(self):
        session, _ = self.session({self.NEW: b"sep"})
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"sep")

    def test_several_directories_without_active_fail(self):
        session, calls = self.session({self.OLD: b"old", self.NEW: b"new"})
        with self.assertRaises(donors.DonorError):
            donors._read_preboot(session, 4, self.SEP)
        self.assertTrue(calls[-1].startswith("/sbin/umount /mnt8"))

    def test_active_without_file_but_other_directory_has_it_fails(self):
        session, _ = self.session({self.OLD: b"old"}, active=self.NEW.encode())
        with self.assertRaises(donors.DonorError):
            donors._read_preboot(session, 4, self.SEP)

    def test_no_directory_returns_empty(self):
        session, _ = self.session({}, active=self.NEW.encode())
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"")
        session, _ = self.session({})
        self.assertEqual(donors._read_preboot(session, 4, self.SEP), b"")


if __name__ == "__main__":
    unittest.main()
