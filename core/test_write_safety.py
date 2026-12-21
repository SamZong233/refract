"""写盘前后的记账与恢复：删卷后记账出错仍要重建卷（H-01）；rootfs 真正开始写 System 时才记"未装"（H-02）。
用假的 APFS、假 ramdisk，不需要设备。core.flow / core.slots_device 依赖 fcntl 与 libc，只能在 Mac/Linux 上导入。"""
import os
import tempfile
import shutil
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["REFRACT_DEVICE"] = "n56"   # core 模块导入时就绑定设备，必须在导入前固定

try:
    from core import flow as flowmod, slots, slots_device
    from core.ramdisk import Ramdisk
    IMPORT_ERROR = None
except (ImportError, OSError, TypeError) as exc:      # Windows：没有 fcntl，ctypes 也找不到 libc
    flowmod = slots = slots_device = Ramdisk = None
    IMPORT_ERROR = exc

SKIP = unittest.skipIf(IMPORT_ERROR is not None, f"本机无法导入 core.flow / core.slots_device：{IMPORT_ERROR}")


def _superblock(name):
    from core.apfs import NAME_OFF, ROLE_OFF
    sb = bytearray(max(NAME_OFF, ROLE_OFF) + 256)
    sb[NAME_OFF:NAME_OFF + len(name)] = name.encode()
    sb[ROLE_OFF:ROLE_OFF + 2] = (1).to_bytes(2, "little")      # role=System，验证写回
    return bytes(sb)


class FakeApfs:
    """记录 append_volume / set_roles；volumes 返回 present 里的卷。"""
    present = {}
    calls = []
    fail_append = None

    def __init__(self, ctx):
        pass

    def volumes(self):
        return [(index, 0, sb) for index, sb in sorted(FakeApfs.present.items())]

    def enc_state(self, sb):
        return "none"

    def append_volume(self, name, encrypted=False, index=None):
        FakeApfs.calls.append(("append", name, index))
        if FakeApfs.fail_append:
            raise FakeApfs.fail_append

    def set_roles(self, roles, write=False, allow_duplicates=False):
        FakeApfs.calls.append(("roles", roles))


@SKIP
class WipeSliceBookkeepingTests(unittest.TestCase):
    def setUp(self):
        FakeApfs.present = {6: _superblock("SystemMac12")}
        FakeApfs.calls = []
        FakeApfs.fail_append = None
        patches = [mock.patch.object(slots_device, "Apfs", FakeApfs),
                   mock.patch.object(slots_device, "delete_slice"),
                   mock.patch.object(slots_device.log, "warn"),
                   mock.patch.object(slots_device.log, "log")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_rebuild_runs_even_if_bookkeeping_fails(self):
        def broken():
            raise OSError("volumes.json 写不进去")
        with self.assertRaises(OSError):
            slots_device.wipe_slice(SimpleNamespace(), mock.Mock(), 6, on_deleted=broken)
        self.assertIn(("append", "SystemMac12", 6), FakeApfs.calls)
        self.assertIn(("roles", {6: 1}), FakeApfs.calls)

    def test_bookkeeping_runs_before_rebuild(self):
        order = []
        FakeApfs.calls = order
        slots_device.wipe_slice(SimpleNamespace(), mock.Mock(), 6, on_deleted=lambda: order.append("marked"))
        self.assertEqual(order[0], "marked")
        self.assertEqual(order[1], ("append", "SystemMac12", 6))

    def test_rebuild_error_wins_over_bookkeeping_error(self):
        FakeApfs.fail_append = RuntimeError("newfs 失败")
        def broken():
            raise OSError("记账失败")
        with self.assertRaises(RuntimeError):
            slots_device.wipe_slice(SimpleNamespace(), mock.Mock(), 6, on_deleted=broken)


class FakeStream:
    """stream 补丁：像真的补丁那样先读写挂 System，再写。"""
    role = "stream"
    manual = False
    id = "rootfs.fake_stream"
    note = "测试"

    def __init__(self, events, fail_before_mount=False):
        self.events = events
        self.fail_before_mount = fail_before_mount

    def apply(self, ctx):
        if self.fail_before_mount:
            raise RuntimeError("构建改写层失败")
        ctx.ssh.mount(ctx.t["mounts"]["system_b"], "/mnt6")
        self.events.append("write")


@SKIP
class RootfsMarkNotInstalledTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="rootfs-test-")
        self.addCleanup(shutil.rmtree, self.work, True)
        self.events = []
        ctx = SimpleNamespace(dry_run=False, slot={"id": "macos12-1"}, t={"mounts": {"system_b": 6, "native": 1}},
                              hook=lambda *a: None, close_source_mounts=lambda: None,
                              wk=lambda name: os.path.join(self.work, name), installation=mock.Mock())
        rd = Ramdisk.__new__(Ramdisk)
        rd.ctx = ctx
        rd.sh = lambda cmd, **kw: self.events.append(("sh", cmd)) or b""
        ctx.ssh = rd
        self.ctx = ctx
        os.makedirs(ctx.wk(".checkpoints"))
        self.old_marker = os.path.join(ctx.wk(".checkpoints"), "rootfs.overlay")
        open(self.old_marker, "w").close()
        for p in (mock.patch.object(flowmod.Flow, "_jailbreak_guard"),
                  mock.patch.object(flowmod.Flow, "_need_ramdisk"),
                  mock.patch.object(slots, "mutate", side_effect=lambda path, fn: self.events.append("mark")),
                  mock.patch("core.slots_cli.state_path", return_value="volumes.json")):
            p.start()
            self.addCleanup(p.stop)

    def flow(self, patch):
        flow = flowmod.Flow.__new__(flowmod.Flow)
        flow.ctx, flow.sel, flow.rd, flow.allow_manual = self.ctx, {"rootfs": [patch]}, self.ctx.ssh, False
        return flow

    def test_failure_before_any_write_keeps_system_installed(self):
        self.ctx.installation.prepare.side_effect = RuntimeError("donor 门禁")
        with self.assertRaises(RuntimeError):
            self.flow(FakeStream(self.events)).rootfs()
        self.assertNotIn("mark", self.events)
        self.assertTrue(os.path.exists(self.old_marker), "System 没动时旧断点不该清")
        self.assertIsNone(self.ctx.before_system_rw)

    def test_failure_inside_stream_before_mount_keeps_system_installed(self):
        with self.assertRaises(RuntimeError):
            self.flow(FakeStream(self.events, fail_before_mount=True)).rootfs()
        self.assertNotIn("mark", self.events)

    def test_marked_once_before_first_rw_mount(self):
        self.flow(FakeStream(self.events)).rootfs()
        self.assertEqual(self.events.count("mark"), 1)
        first_mount = next(i for i, e in enumerate(self.events) if isinstance(e, tuple) and "mount_apfs" in e[1])
        self.assertLess(self.events.index("mark"), first_mount)
        self.assertFalse(os.path.exists(self.old_marker))
        self.assertTrue(flowmod.rootfs_complete(self.ctx))

    def test_read_only_or_other_slice_mount_does_not_mark(self):
        hook = mock.Mock()
        self.ctx.before_system_rw = hook
        self.ctx.ssh.mount(6, "/mnt6", ro=True)
        self.ctx.ssh.mount(1, "/mnt1")
        hook.assert_not_called()
        self.ctx.ssh.mount(6, "/mnt6")
        hook.assert_called_once_with()

    def test_bookkeeping_failure_aborts_before_mount(self):
        slots.mutate.side_effect = OSError("记录写不进去")
        with self.assertRaises(OSError):
            self.flow(FakeStream(self.events)).rootfs()
        self.assertFalse(any(isinstance(e, tuple) and "mount_apfs" in e[1] for e in self.events))
        self.assertNotIn("write", self.events)


if __name__ == "__main__":
    unittest.main()
