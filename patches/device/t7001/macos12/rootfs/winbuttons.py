"""窗口按钮触摸放大：前台窗口关闭/最小化/缩放按钮的位置发给触摸插件，见 impl/rootfs/winbuttons.py。"""
from core.patch import Patch


class WindowButtons(Patch):
    id = "rootfs.winbuttons"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    settings = {"window_button_targets": True}        # 同 impl/rootfs/winbuttons.py SETTING 与 enabled()
    note = "refract-winbuttons：发布前台窗口三个标准按钮的位置（com.refract.winbuttons），触摸插件把附近的点按吸上去"

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.winbuttons import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.winbuttons import AGENT_BINARY, PLIST, build, enabled
        root, _ = build(ctx)
        install = enabled(ctx)
        ctx.patch_reports[self.id] = dict(installed=install)
        ctx.installation.mount_system()
        ctx.ssh.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        if not install:     # 之前装过、这次关掉：删掉旧的代理
            ctx.ssh.sh(f"/bin/rm -f /mnt6/{AGENT_BINARY} /mnt6/{PLIST}")
        ctx.ssh.sync()
