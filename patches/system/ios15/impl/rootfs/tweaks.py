"""iOS 15 tweak 注入（rootless + rootful）。底料见 patches/lib/tweaks。

15 的 /sbin/launchd 参与 keybag/systembag 启动校验：keybag_boot（overlay 阶段）先按原生
哈希校验过 launchd，本补丁在 finalize 阶段才改它，哈希门不冲突；改后的 launchd 靠
amfi_get_out_of_my_way=1 加载。systemhook 的 posix_spawn 黑名单已含 keybagd/
init_data_protection 等解锁链助手，不影响加密 Data 启动。

部署只动 System（Data 此阶段未挂）：systemhook + 打补丁的 launchd 直接写 /mnt6；ellekit
运行时先放 System 暂存 STAGE，rootless 由 firstboot 拷到 /var/jb，rootful 本就在 /usr/lib。
"""
import subprocess
from pathlib import Path

from core.context import REPO
from patches.lib import tweaks as common

OUT = Path(REPO) / "ipsw/cache/derived/ios15-19H422/rootfs/tweaks"
LAUNCHD = "sbin/launchd"
STAGE = "usr/lib/refract-tweaks"              # System 上的 ellekit 暂存（rootless firstboot 拷到 /var/jb）
PRESERVE = "--preserve-metadata=identifier,entitlements,requirements,flags"


def _sign(path, preserve=True):
    cmd = ["codesign", "-s", "-", "-f", "--pagesize", "4096", "--digest-algorithm=sha256"]
    if preserve:
        cmd.append(PRESERVE)
    subprocess.run(cmd + [str(path)], check=True, capture_output=True)
    return _cdhash(path)


def _cdhash(path):
    import re
    info = subprocess.run(["codesign", "-dvvv", str(path)], capture_output=True, text=True).stderr
    match = re.search(r"CDHash=([0-9a-f]{40})", info)
    if match is None:
        raise ValueError(f"{path}: 读不到 CDHash")
    return match.group(1)


def build(mode):
    jb_prefix = "/var/jb" if mode == "rootless" else ""
    OUT.mkdir(parents=True, exist_ok=True)
    hook, hook_cdhash = common.build_systemhook(OUT, jb_prefix, lambda p: _sign(p, preserve=False))
    ellekit = common.stage_ellekit(OUT, jb_prefix, lambda p: _sign(p, preserve=False))
    return dict(mode=mode, jb_prefix=jb_prefix, systemhook=hook, systemhook_cdhash=hook_cdhash,
                ellekit=[r for _, r in ellekit])


def deploy(ctx, mode):
    report = build(mode)
    session = ctx.ssh
    ctx.installation.mount_system()
    if not any(f"on /mnt6 " in l for l in session.sh("/sbin/mount").decode().splitlines()):
        raise ValueError("System 未挂载于 /mnt6")
    # launchd：改已部署到 /mnt6 的那份，插 LC_LOAD_WEAK_DYLIB，4K 重签（保留 entitlements）。
    # 重跑 finalize 时 /mnt6 上的已是打过的版本：不再插（会重复），原样取它的 cdhash。
    current = session.sh("cat /mnt6/" + LAUNCHD)
    out_launchd = OUT / "launchd"
    launchd_patched = common.has_systemhook(current)
    if launchd_patched:
        out_launchd.write_bytes(current)
        launchd_cdhash = _cdhash(out_launchd)
    else:
        out_launchd.write_bytes(common.patch_launchd(current))
        launchd_cdhash = _sign(out_launchd, preserve=True)
    # System 直写：systemhook（launchd 加载时即可用）+ 打补丁的 launchd
    session.sh("mkdir -p /mnt6/usr/lib")
    session.deploy_path(str(report["systemhook"]), "/mnt6/usr/lib/refract-systemhook.dylib", uid=0, gid=0)
    session.sh("chmod 755 /mnt6/usr/lib/refract-systemhook.dylib")
    if not launchd_patched:
        session.deploy_path(str(out_launchd), "/mnt6/" + LAUNCHD, uid=0, gid=0)
        session.sh("chmod 755 /mnt6/" + LAUNCHD)
    # ellekit：rootful 直落 System /usr/lib、/Library；rootless 先放 STAGE，firstboot 拷到 /var/jb
    base = f"/mnt6/{STAGE}" if mode == "rootless" else "/mnt6"
    for _src, dst_rel, _id in common.ELLEKIT:
        local = OUT / "ellekit" / dst_rel
        remote = f"{base}/{dst_rel}"
        session.sh(f'mkdir -p "{remote.rsplit("/", 1)[0]}"')
        session.deploy_path(str(local), remote, uid=0, gid=0)
    session.sh(f'mkdir -p "{base}/usr/lib/TweakInject"' if mode == "rootful"
               else f'mkdir -p "/mnt6/{STAGE}/usr/lib/TweakInject"')
    session.sync()
    report.update(launchd_cdhash=launchd_cdhash, launchd_already_patched=launchd_patched)
    (OUT / "tweaks.cdhashes").write_text(f"{report['systemhook_cdhash']}\n{launchd_cdhash}\n")
    return report
