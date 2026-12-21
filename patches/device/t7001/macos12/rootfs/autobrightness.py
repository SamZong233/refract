"""亮度下限（防止滑块到 0 时黑屏）与可选的环境光自动亮度（默认关），见 impl/rootfs/autobrightness.py。"""
from core.patch import Patch


class Autobrightness(Patch):
    id = "rootfs.autobrightness"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    settings = {"brightness_floor": True, "auto_brightness": False}   # 同 impl/rootfs/autobrightness.py enabled()
    note = "refract-autobrightnessd：亮度下限约 4 nits（FloorNits 默认值）；auto_brightness 开时按环境光调亮度（CoreBrightness 自动亮度开着则让路）"

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.autobrightness import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.autobrightness import build, enabled
        root, _ = build(ctx)
        install, auto = enabled(ctx)
        ctx.patch_reports[self.id] = dict(floor=install, auto=auto)
        ctx.installation.mount_system()
        ctx.ssh.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        if not install:     # 之前装过、这次关掉：删掉旧的代理
            ctx.ssh.sh("/bin/rm -f /mnt6/usr/libexec/refract-autobrightnessd "
                       "/mnt6/System/Library/LaunchAgents/com.refract.autobrightness.plist")
        ctx.ssh.sync()
