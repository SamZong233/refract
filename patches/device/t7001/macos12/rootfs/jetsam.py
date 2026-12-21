"""macOS 自带的 jetsam 表按 2 GB + iOS 内核调档：显示、输入、登录与关键守护进程排在 App 之后被杀。"""
from core.patch import Patch


class Jetsam(Patch):
    id = "rootfs.jetsam"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    note = ("jetsam 表：WindowServer/hidd/触摸/屏幕键盘/watchdogd 19，登录与关键守护进程 18，音频蓝牙 Wi-Fi 12，Dock 等 11；"
            "显示、输入、登录、看门狗另给 1536 MB 非致命软上限（max_task_pmem 的 1024 MB 系统级上限是致命的）")

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.jetsam import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.jetsam import build
        root, changes, limits = build(ctx)
        ctx.patch_reports[self.id] = dict(raised=[f"{c}/{label}: {old}→{new}" for c, label, old, new in changes],
                                          limits=[f"{c}/{label}: {old}→{new}" for c, label, old, new in limits])
        ctx.installation.mount_system()
        ctx.ssh.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        ctx.ssh.sync()
