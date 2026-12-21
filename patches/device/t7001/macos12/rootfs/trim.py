"""精简后台服务与外观默认值（端口配置 trim_* 与 visual_defaults，各自独立开关），见 impl/rootfs/trim.py。"""
from core.patch import Patch


class Trim(Patch):
    id = "rootfs.trim"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    after = ("rootfs.macos_userland",)
    # 开关与默认值（ports 没写按关），见 impl/rootfs/trim.py SETTINGS；系统记录可覆盖（slots set --setting）
    settings = {name: False for name in ("trim_software_update", "trim_find_my", "trim_classroom_screentime",
                                         "trim_tips_gamecenter", "trim_spotlight_content", "trim_siri_suggestions",
                                         "trim_analytics_submission", "visual_defaults", "reduce_transparency")}
    note = ("停自动更新、查找我的 Mac、课堂/屏幕使用时间、提示/Game Center、Siri 与建议的后台任务，"
            "Spotlight 不索引 /Users，不自动提交分析；新用户首次登录减少透明度、静态墙纸（开关见 ports/j81.py）")

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.trim import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.trim import FIRSTLOGIN_PLIST, FIRSTLOGIN_SCRIPT, build
        root, report = build(ctx)
        ctx.patch_reports[self.id] = report
        ctx.installation.mount_system()
        session = ctx.ssh
        session.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        if not (root / FIRSTLOGIN_PLIST).exists():     # 之前装过、这次两个用户级开关都关了：删掉旧的首次登录代理
            session.sh(f"/bin/rm -f /mnt6/{FIRSTLOGIN_SCRIPT} /mnt6/{FIRSTLOGIN_PLIST}")
        session.sync()
