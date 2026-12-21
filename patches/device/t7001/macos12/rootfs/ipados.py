"""从原机 iPadOS 搬来的用户态部件（A8X 显卡驱动与编译器、BlueTool、蓝牙串口软链接、触摸屏插件与固件）覆盖到 System。"""
from core.patch import Patch


class Ipados(Patch):
    id = "rootfs.ipados"
    layer = "rootfs"
    role = "overlay"
    feature = "macos"
    requires = ("rootfs.macos_userland",)
    settings = {"disable_background_gpu_analysis": True}   # 同 impl/rootfs/ipados.py GPU_ANALYSIS_SETTING
    note = "iPadOS 15.8.8 的 A8X Metal 驱动/编译器、BlueTool、触摸屏插件，改成 macOS 平台、4K 重签"

    def replaces(self, ctx):
        from core.patch import files_under
        from patches.device.t7001.macos12.impl.rootfs.ipados import build
        return files_under(build(ctx)[0])

    def apply(self, ctx, art=None):
        from patches.device.t7001.macos12.impl.rootfs.ipados import OBSOLETE, build
        root, _ = build(ctx)
        ctx.installation.mount_system()
        ctx.ssh.deploy_path(str(root), "/mnt6", uid=0, gid=0)
        # 早先版本装上去、现在不再产出的文件（如旧的 com.refract.bluetooth-uart.plist）：覆盖层删不掉，这里显式删
        ctx.ssh.sh("/bin/rm -f " + " ".join(f'"/mnt6/{rel}"' for rel in OBSOLETE))
        ctx.ssh.sync()
