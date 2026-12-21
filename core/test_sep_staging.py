"""SEP 固件加载位置的选择（R-19）：没有绑定系统的设备会话（slots identify/delete/format）绝不把原机卷
读写挂载；先从只读挂载的原机 Preboot 直接加载，其次暂存在 ramdisk 内存盘，都不行就停下。
绑定了系统时照旧暂存在它自己的 System 卷上。用模拟的 ramdisk 命令行，不需要设备。
core.ramdisk 依赖 libc（decmpfs），只能在 Mac/Linux 上导入。"""
import os
import plistlib
import re
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["REFRACT_DEVICE"] = "j81"   # 用例按 j81 的分区（Preboot 在 s4）写；core 模块导入时就绑定设备

try:
    from core import log
    from core.ramdisk import Ramdisk
    IMPORT_ERROR = None
except (ImportError, OSError, TypeError) as exc:      # Windows：ctypes 找不到 libc
    log = Ramdisk = None
    IMPORT_ERROR = exc

SKIP = unittest.skipIf(IMPORT_ERROR is not None, f"本机无法导入 core.ramdisk：{IMPORT_ERROR}")

NATIVE_BUILD = "19H422"
SEP_REL = "usr/standalone/firmware/sep-firmware.img4"
SLICES = {"system": 1, "data": 2, "hardware": 3, "preboot": 4, "update": 5}


class FakeDevice:
    """按命令文本模拟 ramdisk 上的 shell：挂载表、Preboot 内容、SEP 状态、内存盘工具。"""

    def __init__(self, preboot_sep=True, s1_build=NATIVE_BUILD, ram_tools=True, free_points=("/mnt3",),
                 preboot_sep_dead=False):
        self.mounts = {}                 # 挂载点 -> (设备, 只读?)
        self.preboot_sep = preboot_sep
        self.preboot_sep_dead = preboot_sep_dead     # Preboot 上的固件 --load 之后 SEP 仍不应答
        self.loads = []
        self.s1_build = s1_build
        self.ram_tools = ram_tools
        self.free_points = set(free_points)
        self.sep_loaded = None
        self.commands = []
        self.deployed = []

    def table(self):
        return "".join(f"{dev} on {point} ({'hfs' if 'disk0' not in dev else 'apfs'}, local"
                       f"{', read-only' if ro else ''})\n"
                       for point, (dev, ro) in sorted(self.mounts.items())).encode()

    def sh(self, cmd, data=None, check=True, timeout=120):
        self.commands.append(cmd)
        if cmd == "/sbin/mount":
            return self.table()
        if "seputil --ping" in cmd:
            return b"ok" if self.sep_loaded else b"ping failed"
        load = re.search(r'seputil --load "([^"]+)"', cmd)
        if load:
            self.loads.append(load.group(1))
            if not (self.preboot_sep_dead and load.group(1).startswith("/mnt8/")):
                self.sep_loaded = load.group(1)
            return b""
        mount = re.search(r"mount_apfs (-o ro )?/dev/disk0s1s(\d+) (/mnt\d)", cmd)
        if mount:
            if "grep -q" in cmd and mount.group(3) in self.mounts:
                return b""
            self.mounts[mount.group(3)] = (f"/dev/disk0s1s{mount.group(2)}", bool(mount.group(1)))
            return b""
        if cmd.startswith("/sbin/umount"):
            self.mounts.pop(cmd.split()[1], None)
            return b""
        if cmd.startswith('test -s "/mnt1/'):
            return b""                                   # iOS 15：s1 上没有 SEP 固件
        if "SystemVersion.plist" in cmd:
            return plistlib.dumps({"ProductBuildVersion": self.s1_build}) if "/mnt1" in self.mounts else b""
        if cmd.startswith("for d in /mnt8/"):
            if "/mnt8" in self.mounts and self.preboot_sep:
                return b"ABCDEF0123\n"
            return b""
        if cmd.startswith("cat /mnt8/active"):
            return b"ABCDEF0123\n" if "/mnt8" in self.mounts else b""
        if cmd.startswith("for t in /usr/sbin/hdik"):
            return b"" if self.ram_tools else b"/usr/sbin/hdik\n"
        test_dir = re.match(r"test -d (/mnt\d) && echo yes", cmd)
        if test_dir:
            return b"yes\n" if test_dir.group(1) in self.free_points else b""
        if "hdik -nomount ram://" in cmd:
            point = cmd.rsplit(" ", 1)[1]
            self.mounts[point] = ("/dev/disk2", False)
            return b"/dev/disk2\n"
        return b""

    def rw_native(self):
        """有没有原机卷（s1–s5）被读写挂载过，或被 mount -u -w 改成读写。"""
        rw = [c for c in self.commands if "mount -u -w" in c]
        rw += [c for c in self.commands if re.search(r"mount_apfs /dev/disk0s1s[1-5] ", c)]
        return rw


def make_rd(device, slot=None, system_b=None, donor=None):
    ctx = SimpleNamespace(
        t={"mounts": {"native": 1, "system_b": system_b, "data_b": None},
           "slices": dict(SLICES), "native": {"build": NATIVE_BUILD}},
        slot=slot, donor_dir=donor)
    rd = Ramdisk.__new__(Ramdisk)
    rd.ctx = ctx
    rd.sh = device.sh
    rd._deploy_file = lambda local, dest: device.deployed.append(dest)
    return rd


@SKIP
class SepStagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="refract-sep-test-")
        self.donor = os.path.join(self.tmp, "donor")
        os.makedirs(os.path.join(self.donor, os.path.dirname(SEP_REL)))
        with open(os.path.join(self.donor, SEP_REL), "wb") as stream:
            stream.write(b"\x30" * 4096)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_device_session_loads_from_readonly_preboot(self):
        device = FakeDevice()
        make_rd(device, donor=self.donor).ensure_sep()
        self.assertEqual(device.sep_loaded, "/mnt8/ABCDEF0123/" + SEP_REL)
        self.assertEqual(device.rw_native(), [])
        self.assertEqual(device.deployed, [])                  # 不暂存
        self.assertIn("/mnt8", [c.split()[1] for c in device.commands if c.startswith("/sbin/umount")])
        self.assertTrue(any("mount_apfs -o ro /dev/disk0s1s4 /mnt8" in c for c in device.commands))

    def test_device_session_stages_donor_in_ram_disk(self):
        device = FakeDevice(preboot_sep=False)
        make_rd(device, donor=self.donor).ensure_sep()
        self.assertEqual(device.sep_loaded, "/mnt3/.refract-sep-firmware.img4")
        self.assertEqual(device.deployed, ["/mnt3/.refract-sep-firmware.img4"])
        self.assertEqual(device.rw_native(), [])
        self.assertNotIn("/mnt3", device.mounts)               # 用完卸载

    def test_preboot_load_without_ping_falls_back_to_donor(self):
        device = FakeDevice(preboot_sep_dead=True)
        with mock.patch("core.ramdisk.time.sleep"):
            make_rd(device, donor=self.donor).ensure_sep()
        self.assertEqual(device.loads[0], "/mnt8/ABCDEF0123/" + SEP_REL)       # 先试了 Preboot
        self.assertEqual(device.sep_loaded, "/mnt3/.refract-sep-firmware.img4")  # 没应答，改走 donor
        self.assertEqual(device.rw_native(), [])
        self.assertNotIn("/mnt8", device.mounts)

    def test_ram_disk_detach_is_attempted_after_unmount(self):
        device = FakeDevice(preboot_sep=False)
        make_rd(device, donor=self.donor).ensure_sep()
        detach = [c for c in device.commands if "hdiutil detach" in c]
        self.assertEqual(len(detach), 1)
        self.assertIn("/dev/disk2", detach[0])
        self.assertFalse(any("disk0" in c for c in detach))

    def test_device_session_skips_preboot_when_s1_is_not_native(self):
        device = FakeDevice(s1_build="21G115")
        make_rd(device, donor=self.donor).ensure_sep()
        self.assertEqual(device.sep_loaded, "/mnt3/.refract-sep-firmware.img4")
        self.assertFalse(any("/mnt8" in c and "mount_apfs" in c for c in device.commands))
        self.assertEqual(device.rw_native(), [])

    def test_device_session_fails_closed_without_ram_disk(self):
        device = FakeDevice(preboot_sep=False, ram_tools=False)
        with self.assertRaises(log.Die):
            make_rd(device, donor=self.donor).ensure_sep()
        self.assertIsNone(device.sep_loaded)
        self.assertEqual(device.deployed, [])
        self.assertEqual(device.rw_native(), [])

    def test_device_session_fails_closed_without_free_mountpoint(self):
        device = FakeDevice(preboot_sep=False, free_points=())
        with self.assertRaises(log.Die):
            make_rd(device, donor=self.donor).ensure_sep()
        self.assertEqual(device.deployed, [])
        self.assertEqual(device.rw_native(), [])

    def test_bound_system_keeps_staging_on_its_system_volume(self):
        device = FakeDevice()
        rd = make_rd(device, slot={"system": 6, "data": 7}, system_b=6, donor=self.donor)
        rd.mount = lambda slice_no, mnt, ro=False: device.mounts.__setitem__(mnt, (f"/dev/disk0s1s{slice_no}", ro))
        rd.ensure_sep()
        self.assertEqual(device.sep_loaded, "/mnt6/.refract-sep-firmware.img4")
        self.assertFalse(any("/mnt8" in c and "mount_apfs" in c for c in device.commands))   # 有记录时不走 Preboot
        self.assertNotIn("/mnt6", device.mounts)
        self.assertEqual(device.rw_native(), [])

    def test_bound_system_ignores_writable_native_mount(self):
        device = FakeDevice()
        device.mounts["/mnt6"] = ("/dev/disk0s1s2", False)     # 不该出现：原机 Data 读写挂着
        device.mounts["/mnt7"] = ("/dev/disk0s1s7", False)     # 本系统的 Data
        rd = make_rd(device, slot={"system": 6, "data": 7}, system_b=6, donor=self.donor)
        directory, release = rd._sep_stage_on_system(6)
        self.assertEqual(directory, "/mnt7")

    def test_bound_to_native_data_volume_is_refused(self):
        device = FakeDevice()
        rd = make_rd(device, slot={"system": 2, "data": 7}, system_b=2)
        rd.mount = lambda *a, **k: self.fail("不该挂载原机 Data")
        with self.assertRaises(log.Die):
            rd._sep_stage_on_system(2)

    def test_overwrite_install_may_stage_on_its_own_s1(self):
        rd = make_rd(FakeDevice(), slot={"system": 1, "data": 2}, system_b=1)
        self.assertNotIn(1, rd._native_slices())
        self.assertIn(4, rd._native_slices())


if __name__ == "__main__":
    unittest.main()
