"""温控：把原机 iPadOS 15.8.8 的 thermalmonitord 整个搬来，顶替 macOS 自带的。

状态：补丁本身默认关（ctx.t 没写 ios_thermalmonitord 时不装）；**j81 在 ports/j81.py 里已开启**（用户 2026-12-22
决定），但**从没在设备上跑过**。装上后的第一次开机请按下面"要观察的症状"核对一遍。

现状：macOS 12 的 thermalmonitord 只有 Mac 机型的模型（字符串 "no thermal model for device"），在 J81 上没有
持续温控；硬件只剩 SoC 的 dietempctl（设备树 loop-release-temp 80 ℃）与 tempsensor 的 alarm-temp 100 ℃ 兜底。
电量计插件的 OSThermalNotificationCurrentLevel 以前恒报 Normal，现在读 com.apple.system.thermalstatus /
thermalpressurelevel（gasgauge_compat.c），有人写就是真实等级。

真正的等价物是 iPadOS 15.8.8 自己的 thermalmonitord：J81 是 15 原生支持的机型，**温控模型与标定都在 Apple 的
二进制里**（t7000 的 N56 移植要从 iOS 12 搬模型，J81 不需要），也就不需要离线拿不到的设备标定。做法同 oscar.py：
原样拷 /usr/libexec/thermalmonitord、它的 LaunchDaemon 与 System/Library/ThermalMonitor（若有），
LC_BUILD_VERSION 改 macOS、依赖路径按原样（macOS 有同名框架）、保留原权限 ad-hoc 重签、进信任缓存。

已知风险——
- 依赖：iOS 版可能链接 macOS 没有的框架（构建时逐条检查，缺任何一个就不装、打日志，不会装出起不来的东西）；
  有同名框架但缺符号时，dyld 启动即失败，launchd 节流重启（日志里能看到），不影响别的进程；
- 行为：它直接控制 CLPC（CPU/GPU 性能上限）、背光上限，并发 thermalstatus 通知；读不到某些传感器时可能
  保守降频，整机变慢；
- 与 macOS 版同 Label（com.apple.thermalmonitord），整文件替换，不会两份同时跑。

要观察的症状（在 iPad 的 macOS 里）：
- 起没起来：`log show --last 10m --predicate 'process == "thermalmonitord"' | tail`，有没有 dyld 报错、
  反复退出（launchd "exited due to"、"throttling respawn"）；`pgrep -l thermalmonitord` 应有一个常驻进程；
- 等级对不对：`pmset -g therm`（CPU_Speed_Limit 平时应是 100，"No thermal warning level"）；
  `log stream --predicate 'process == "thermalmonitord"'` 看压力等级和降频的决定；
- 副作用：平时（不热）也明显变慢、CPU_Speed_Limit 长期低于 100、屏幕亮度被压低拉不上去，或者反过来
  长时间高负载后机身烫手、没有任何降频，都说明模型在 macOS 上不对，应关掉。

关：ports/j81.py 改成 "ios_thermalmonitord": False（或 `refract.py slots set <编号> --setting ios_thermalmonitord=false`），
重建后重跑 patch-rootfs（`refract.py patch-rootfs --system <编号>`，再 `build`）：设备上换回 macOS 原版两文件
（见 rootfs/thermal.py），不用重装、不清数据。开：同样改回 True 再走一遍。
"""
import plistlib
import shutil
from pathlib import Path

from core import log
from patches.system.macos12.impl.rootfs import ios_binary

SETTING = "ios_thermalmonitord"
DAEMON = "usr/libexec/thermalmonitord"
PLIST = "System/Library/LaunchDaemons/com.apple.thermalmonitord.plist"
CONFIG_DIR = "System/Library/ThermalMonitor"
MAC_CACHE = "System/Library/dyld/dyld_shared_cache_arm64e"


def enabled(ctx):
    return bool(ctx.t.get(SETTING, False))


def _missing(dependencies, mac):
    """macOS 用户态里找不到的依赖（盘上文件或 DSC 里的映像；框架按 Versions/A|C 也认）。"""
    from core.dyld_cache import DyldCache
    with DyldCache(mac / MAC_CACHE) as cache:
        images = set(cache.images)

    def present(path):
        if path in images or (mac / path.lstrip("/")).exists():
            return True
        directory, name = path.rsplit("/", 1)
        return directory.endswith(".framework") and any(f"{directory}/Versions/{v}/{name}" in images for v in "AC")
    return [d for d in dependencies if not present(d)]


def build(ctx):
    """返回 (覆盖层根目录, cdhash 列表)。没开或依赖不全时为空层。"""
    cached = getattr(ctx, "_refract_thermal", None)
    if cached:
        return cached
    work = Path(ctx.wk("macos-thermal"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    hashes = []
    if enabled(ctx):
        ipad, mac = Path(ctx.mount_rootfs(ctx.t["gpu_source"])), Path(ctx.mount_userland())
        source = ipad / DAEMON
        missing = _missing(ios_binary.loads(source), mac) if source.exists() else [f"/{DAEMON}"]
        if missing:
            log.warn(f"ios_thermalmonitord：macOS 缺 {', '.join(missing)}，不装 iPadOS 的 thermalmonitord")
        else:
            binary = root / DAEMON
            binary.parent.mkdir(parents=True)
            shutil.copy2(source, binary)
            ios_binary.retarget(binary, {p: p for p in ios_binary.loads(binary)})
            binary.chmod(0o755)
            hashes.append(ios_binary.sign(binary, ios_binary.entitlements(source)))
            (root / PLIST).parent.mkdir(parents=True)
            job = plistlib.loads((ipad / PLIST).read_bytes())
            (root / PLIST).write_bytes(plistlib.dumps(job))
            if (ipad / CONFIG_DIR).is_dir():
                shutil.copytree(ipad / CONFIG_DIR, root / CONFIG_DIR)
            log.log(f"ios_thermalmonitord：已搬 iPadOS 的 thermalmonitord（{hashes[0]}）")
    ctx._refract_thermal = (root, hashes)
    return root, hashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]
