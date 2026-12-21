"""Home 键（单击显示桌面、双击调度中心、长按启动台）与电源键（短按锁屏睡眠、长按关机对话框），见 impl/rootfs/homed.py。"""
from core.patch import Patch


class HardwareButtons(Patch):
    id = "rootfs.hardware_buttons"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    settings = {"hardware_buttons": True}             # 同 impl/rootfs/homed.py SETTING 与 enabled()
    note = "refract-homed：旁听 AppleM68Buttons 的 Home（0x0C/0x40）与电源键（0x0C/0x30），不拦截事件"

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.homed import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.homed import DAEMON, PLIST, build, enabled
        root, _ = build(ctx)
        install = enabled(ctx)
        ctx.patch_reports[self.id] = dict(installed=install)
        ctx.installation.mount_system()
        ctx.ssh.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        if not install:     # 之前装过、这次关掉：删掉旧的代理
            ctx.ssh.sh(f"/bin/rm -f /mnt6/{DAEMON} /mnt6/{PLIST}")
        ctx.ssh.sync()
