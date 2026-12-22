"""精简后台服务与外观默认值（用户 2026-12-22 选定）：2 GB 的 J81 上少跑几个用不上的后台服务，并防止自动装系统更新。

每组一个端口配置开关（ctx.t，写在 ports/j81.py 的 macos12 项里；没写按关处理）：

| 开关 | 做什么 |
| --- | --- |
| trim_software_update | 关自动检查/下载/安装更新（偏好），停更新通知代理。本移植只支持 21G115，自动装上新版本就起不来了 |
| trim_find_my | 停"查找我的 Mac"的守护进程/代理（findmydeviced、FindMyMacd 及各自的用户代理） |
| trim_classroom_screentime | 停课堂（studentd）、屏幕使用时间（ScreenTimeAgent）、使用情况记录（UsageTrackingAgent） |
| trim_tips_gamecenter | 停提示（tipsd）、Game Center（gamed） |
| trim_spotlight_content | Spotlight 不索引用户目录（/Users 加进隐私排除），App 与系统设置照常能搜 |
| trim_siri_suggestions | 停 Siri 代理与建议/知识类后台服务；新用户首次登录时把 Siri 设为关 |
| trim_analytics_submission | 不自动提交诊断与分析数据（只关提交；ReportCrash 和本地日志照旧） |
| visual_defaults | 新用户首次登录时换成静态纯色墙纸（只播种一次，之后用户可自己改） |
| reduce_transparency | 新用户首次登录时打开"减少透明度"（默认关：用户觉得没毛玻璃的 Dock 像没 GPU 驱动） |

三种做法：
1. launchd 配置（系统卷 System/Library/Launch{Daemons,Agents}）：同 ipados.py 的 disable_background_gpu_analysis
   （G-04）——开关开时层里放标了 Disabled 的副本，关时放系统盘上的原版（逐字节），安装时把之前写上去的
   Disabled 副本覆盖回原样。找配置先按 Label 精确匹配（凭 macOS 12 的经验写，未离线核对）；按
   Program/ProgramArguments[0]（程序路径已在 21G115 的用户态里核对过存在）匹配到的，只有 Label 在本组允许列表里
   （本组的 Label 或其 "Label." 子项，见 find_jobs）才停，免得误停共用同一个程序的别的任务；每条匹配和每条
   被拒的匹配都打日志。一个都找不到的只打日志、不报错。
   Disabled 只是默认值：用户可以 `sudo launchctl enable system/<Label>`（代理用 gui/<uid>/<Label>）临时打开。
   设置助理：Disabled 在装系统时就生效，首次开机的设置助理里 Siri、屏幕使用时间、Apple ID（查找我的 Mac）
   这几页背后的服务已经停了。没有改成"设置完成后再用 launchctl disable"：那要按每个用户写 launchd 覆盖表，
   没有上机验证过；这几页请选"稍后"/"不启用"/"以后设置"（docs/j81/macos12.md"精简后台服务"），
   要在设置助理里登录 Apple ID 的，先在菜单里把 trim_find_my 关掉。
2. 系统级偏好与 Spotlight 排除：root 的开机任务 com.refract.trim（/usr/libexec/refract-trim，sh 脚本，
   开关在构建时写进脚本）。开着的组每次开机都核对一遍、不对就改回（端口配置才是准绳）；第一次改之前把原值
   记在 /private/var/db/refract-trim/，组关掉后下次开机按记录恢复原值并删记录——只在当前值仍是 trim 写的值时
   恢复，用户在关掉之前自己改过的不动。Spotlight 排除要冻住 mds：退出（含出错、被杀）时一定 SIGCONT；
   一次开机里两次都没留住就记下来，7 天内不再每次开机去杀 mds。偏好在 Data 卷上，
   装系统时写不进去，所以放到开机时做；重装 rootfs 后脚本换成新开关，下次开机生效。
3. 每个用户只做一次的默认值（visual_defaults，以及 trim_siri_suggestions 的用户偏好）：LaunchAgent
   com.refract.firstlogin-defaults（/usr/libexec/refract-firstlogin-defaults），只在 uid ≥ 501 的图形会话里跑；
   先等本用户的设置助理（首次登录后的 Siri、屏幕使用时间等面板）结束，再写，做完在用户域 com.refract.firstlogin
   记一笔，以后不再碰（用户自己改了不会被改回）。两个都关时不装这个代理（安装时删掉旧的）。

层里只有 plist 和 sh 脚本，没有 Mach-O，不进信任缓存（cdhashes 为空）。
"""
import plistlib
import shutil
from pathlib import Path

from core import log

LAUNCH_DIRS = ("System/Library/LaunchDaemons", "System/Library/LaunchAgents")

# 每组要停的 launchd 任务：(程序路径, Label)。程序路径已在 21G115 的用户态里核对存在（比较前去掉框架的
# /Versions/A 之类的段，None 表示 21G115 上没有这个程序）；Label 凭 macOS 12 的经验写，未离线核对。
# Label 精确命中即算找到；程序路径命中时还要 Label 在本组允许列表里（见 find_jobs），一条都没命中的只打日志。
SU_FW = "/System/Library/PrivateFrameworks/SoftwareUpdate.framework/Resources"
FMM_FW = "/System/Library/PrivateFrameworks/FindMyMac.framework/Resources"
SUGGEST_FW = "/System/Library/PrivateFrameworks/CoreSuggestions.framework/Support"
JOBS = {
    # 只停"有更新"通知与角标。softwareupdated 本身不停：App Store、"软件更新"面板、手动 softwareupdate 都要它；
    # 自动检查/下载/安装由偏好关掉（见 TRIM_SH）
    "trim_software_update": (
        (f"{SU_FW}/SoftwareUpdateNotificationManager.app/Contents/MacOS/SoftwareUpdateNotificationManager",
         "com.apple.SoftwareUpdateNotificationManager"),
    ),
    # 只停"查找我的 Mac"本身。不停 fmfd（查找朋友/共享位置，信息 App 也用）、searchpartyd 与
    # searchpartyuseragent（AirTag/物品、"查找"App 的物品页）：它们不是查找我的 Mac 专用的
    "trim_find_my": (
        ("/usr/libexec/findmydeviced", "com.apple.icloud.findmydeviced"),
        ("/usr/libexec/findmydevice-user-agent", "com.apple.icloud.findmydeviced.findmydevice-user-agent"),
        (f"{FMM_FW}/FindMyMacd", "com.apple.findmymacd"),
        (f"{FMM_FW}/FindMyMacMessenger.app/Contents/MacOS/FindMyMacMessenger", "com.apple.findmymacmessenger"),
    ),
    "trim_classroom_screentime": (
        ("/usr/libexec/studentd", "com.apple.studentd"),
        ("/System/Library/PrivateFrameworks/ScreenTimeCore.framework/ScreenTimeAgent", "com.apple.ScreenTimeAgent"),
        ("/System/Library/PrivateFrameworks/UsageTracking.framework/UsageTrackingAgent",
         "com.apple.UsageTrackingAgent"),
    ),
    # gamecontrollerd / gamecontrolleragentd 不停：蓝牙手柄要它们，不是 Game Center 专用的
    "trim_tips_gamecenter": (
        ("/usr/libexec/tipsd", "com.apple.tipsd"),
        ("/System/Library/PrivateFrameworks/GameCenterFoundation.framework/gamed", "com.apple.gamed"),
    ),
    # 不停 assistantd / assistant_service：听写（没有实体键盘时的另一种输入）走它们，Siri 关着时也只按需拉起。
    # 不停 biomed / BiomeAgent（用的地方太多）、siriactionsd（快捷指令 App）、parsecd（Spotlight、Safari 的联想）、
    # proactived（App 预测）。
    "trim_siri_suggestions": (
        ("/System/Library/CoreServices/Siri.app/Contents/MacOS/Siri", "com.apple.Siri.agent"),
        ("/usr/libexec/siriknowledged", "com.apple.siriknowledged"),
        ("/System/Library/PrivateFrameworks/SiriInference.framework/Support/siriinferenced",
         "com.apple.siriinferenced"),
        (f"{SUGGEST_FW}/suggestd", "com.apple.suggestd"),
        (f"{SUGGEST_FW}/reversetemplated", "com.apple.reversetemplated"),
        ("/usr/libexec/knowledge-agent", "com.apple.knowledge-agent"),
        ("/usr/libexec/proactiveeventtrackerd", "com.apple.proactiveeventtrackerd"),
        ("/System/Library/PrivateFrameworks/CoreParsec.framework/parsec-fbf", "com.apple.parsec-fbf"),
        (None, "com.apple.duetexpertd"),          # 21G115 上没有 duetexpertd 的程序文件，多半找不到
    ),
}
SETTINGS = ("trim_software_update", "trim_find_my", "trim_classroom_screentime", "trim_tips_gamecenter",
            "trim_spotlight_content", "trim_siri_suggestions", "trim_analytics_submission", "visual_defaults",
            "reduce_transparency")

TRIM_SCRIPT = "usr/libexec/refract-trim"
TRIM_PLIST = "System/Library/LaunchDaemons/com.refract.trim.plist"
FIRSTLOGIN_SCRIPT = "usr/libexec/refract-firstlogin-defaults"
FIRSTLOGIN_PLIST = "System/Library/LaunchAgents/com.refract.firstlogin-defaults.plist"
STATE = "/private/var/db/refract-trim"

# 静态墙纸：按顺序取 21G115 上第一张存在的（构建时在原版用户态里找）；纯色图解码便宜，也不像动态墙纸随时间换图
DESKTOP_PICTURES = "System/Library/Desktop Pictures"
WALLPAPER_PREFERENCE = ("Solid Colors/Space Gray Pro.png", "Solid Colors/Space Gray.png",
                        "Solid Colors/Stone.png", "Solid Colors/Black.png")
STATIC_SUFFIXES = (".png", ".jpg", ".jpeg")


def enabled(ctx):
    """{开关: 开没开}；端口配置里没写的按关。"""
    return {name: bool(ctx.t.get(name, False)) for name in SETTINGS}


def _normalize(path):
    """程序路径去掉框架的版本段（/Versions/A、/Versions/Current），launchd 配置里两种写法都有。"""
    if not isinstance(path, str):
        return None
    for part in ("/Versions/A/", "/Versions/Current/", "/Versions/C/"):
        path = path.replace(part, "/")
    return path


def _program(job):
    program = job.get("Program")
    if not program and isinstance(job.get("ProgramArguments"), list) and job["ProgramArguments"]:
        program = job["ProgramArguments"][0]
    return _normalize(program)


def _label_allowed(label, allow):
    """Label 是允许列表里的某一项，或是它的子项（"<项>." 开头，例如带后缀的同一服务）。"""
    return isinstance(label, str) and any(label == item or label.startswith(item + ".") for item in allow)


def find_jobs(mac, wanted, allow=None, group=""):
    """wanted：[(程序路径或 None, Label)]。返回 ([(相对路径, Label)], [一条都没命中的 Label])。mac：原版用户态根目录。

    Label 精确等于 wanted 里的某个 Label 即命中。只按程序路径命中的（Label 不同），Label 还必须在 allow
    （默认就是 wanted 里的这些 Label，按 _label_allowed 允许子项）里，否则不停、只打日志：
    共用同一个程序、Label 不认识的任务（例如同一个二进制的另一种运行方式）不该被顺手停掉。"""
    mac = Path(mac)
    wanted = [(_normalize(program), label) for program, label in wanted]
    programs = {program for program, _ in wanted if program}
    labels = {label for _, label in wanted}
    allow = tuple(allow) if allow is not None else tuple(labels)
    tag = f"trim {group}：" if group else "trim："
    found, hits = [], set()
    for directory in LAUNCH_DIRS:
        folder = mac / directory
        if not folder.is_dir():
            continue
        for plist in sorted(folder.glob("*.plist")):
            try:
                job = plistlib.loads(plist.read_bytes())
            except Exception:                  # 损坏的 plist：不是我们要找的
                continue
            if not isinstance(job, dict):
                continue
            label, program = job.get("Label"), _program(job)
            rel = f"{directory}/{plist.name}"
            if label in labels:
                log.log(f"{tag}按 Label 匹配 {label}（{rel}）")
            elif program in programs and _label_allowed(label, allow):
                log.log(f"{tag}按程序路径匹配 {label}（{rel}，{program}）")
            elif program in programs:
                log.log(f"{tag}程序路径 {program} 命中 {rel}，但 Label {label!r} 不在本组允许列表里，不停")
                continue
            else:
                continue
            found.append((rel, label))
            hits.update((label, program))
    missing = [label for program, label in wanted if label not in hits and not (program and program in hits)]
    return found, missing


def write_jobs(root, mac, found, off):
    """off=True 写标成 Disabled 的副本；否则写原版（逐字节），覆盖之前装过的 Disabled 副本。"""
    for rel, _ in found:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if off:
            job = plistlib.loads((Path(mac) / rel).read_bytes())
            job["Disabled"] = True
            dst.write_bytes(plistlib.dumps(job))
        else:
            dst.write_bytes((Path(mac) / rel).read_bytes())
        dst.chmod(0o644)


def wallpaper(mac):
    """系统卷上的一张静态图（绝对路径）；找不到返回 ""。"""
    folder = Path(mac) / DESKTOP_PICTURES
    for rel in WALLPAPER_PREFERENCE:
        if (folder / rel).is_file():
            return f"/{DESKTOP_PICTURES}/{rel}"
    for sub in (folder / "Solid Colors", folder):
        if sub.is_dir():
            for picture in sorted(sub.iterdir()):
                if picture.is_file() and picture.suffix.lower() in STATIC_SUFFIXES:
                    return "/" + picture.relative_to(mac).as_posix()
    return ""


def _flag(value):
    return "1" if value else "0"


def _sh_quote(text):
    return "'" + text.replace("'", "'\"'\"'") + "'"


TRIM_SH = r"""#!/bin/sh
# Refract：精简后台服务的系统级部分（patches/device/t7001/macos12/impl/rootfs/trim.py 生成，开关在构建时写死）
PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/libexec
SOFTWARE_UPDATE=@SOFTWARE_UPDATE@
SPOTLIGHT=@SPOTLIGHT@
ANALYTICS=@ANALYTICS@
STATE=@STATE@
SU=/Library/Preferences/com.apple.SoftwareUpdate
COMMERCE=/Library/Preferences/com.apple.commerce
DIAG="/Library/Application Support/CrashReporter/DiagnosticMessagesHistory"
VC=/System/Volumes/Data/.Spotlight-V100/VolumeConfiguration.plist
SPOT_PATHS="/Users /System/Volumes/Data/Users"
PB=/usr/libexec/PlistBuddy
say() { /usr/bin/logger -t refract-trim "$*"; echo "$(/bin/date '+%F %T') $*"; }
umask 022
/bin/mkdir -p "$STATE" && /usr/sbin/chown 0:0 "$STATE" && /bin/chmod 700 "$STATE"

# 布尔偏好。记录文件里是第一次改之前的原值：1/0，"-" 表示原来没有这个键
# pref_on <记录名> <域（绝对路径，不带 .plist）> <键> <true|false>
pref_on() {
  rec="$STATE/pref.$1"
  cur=$(/usr/bin/defaults read "$2" "$3" 2>/dev/null) || cur=-
  [ -e "$rec" ] || echo "$cur" > "$rec"
  case $4 in true) want=1 ;; *) want=0 ;; esac
  [ "$cur" = "$want" ] && return 0
  /bin/mkdir -p "$(/usr/bin/dirname "$2")"    # 首次开机 CrashReporter 目录可能还没有
  /usr/bin/defaults write "$2" "$3" -bool "$4" && say "$2 ${3}：$cur → $want"
  [ -f "$2.plist" ] && /bin/chmod a+r "$2.plist"
}
# pref_off <记录名> <域> <键> <trim 当时写的 true|false>：开关关掉后按记录恢复原值。
# 只在当前值仍是 trim 写的值时恢复；用户在这之后自己改过（当前值不同），就尊重用户的值，只删记录
pref_off() {
  rec="$STATE/pref.$1"
  [ -e "$rec" ] || return 0
  old=$(/bin/cat "$rec")
  cur=$(/usr/bin/defaults read "$2" "$3" 2>/dev/null) || cur=-
  case $4 in true) wrote=1 ;; *) wrote=0 ;; esac
  if [ "$cur" != "$wrote" ]; then
    /bin/rm -f "$rec" && say "$2 $3 现在是 ${cur}，不是 trim 写的 ${wrote}（用户改过），保留不恢复"
    return 0
  fi
  case $old in
    -) /usr/bin/defaults delete "$2" "$3" 2>/dev/null ;;
    1) /usr/bin/defaults write "$2" "$3" -bool true ;;
    0) /usr/bin/defaults write "$2" "$3" -bool false ;;
    *) say "$2 $3 的原值记录看不懂（${old}），不恢复" ;;
  esac
  /bin/rm -f "$rec" && say "$2 $3 恢复原值（${old}）"
}

software_update() {
  for kv in AutomaticCheckEnabled AutomaticDownload AutomaticallyInstallMacOSUpdates CriticalUpdateInstall \
            ConfigDataInstall; do
    if [ "$SOFTWARE_UPDATE" = 1 ]; then pref_on "su.$kv" "$SU" "$kv" false; else pref_off "su.$kv" "$SU" "$kv" false; fi
  done
  if [ "$SOFTWARE_UPDATE" = 1 ]; then pref_on commerce.AutoUpdate "$COMMERCE" AutoUpdate false
  else pref_off commerce.AutoUpdate "$COMMERCE" AutoUpdate false; fi
}

analytics() {
  for kv in AutoSubmit ThirdPartyDataSubmit; do
    if [ "$ANALYTICS" = 1 ]; then pref_on "diag.$kv" "$DIAG" "$kv" false; else pref_off "diag.$kv" "$DIAG" "$kv" false; fi
  done
}

# Spotlight 隐私排除：mds 把 VolumeConfiguration.plist 读进内存、退出时可能写回，所以先冻住 mds，
# 改完直接 SIGKILL（不给它写回的机会），launchd 再拉起来读新配置。
# 冻住期间脚本出错或被杀，mds 会一直停着、Spotlight 整个没响应：trap 在任何退出时都补一次 SIGCONT
MDS=system/com.apple.metadata.mds
MDS_FROZEN=0
mds_thaw() {
  [ "$MDS_FROZEN" = 1 ] || return 0
  /bin/launchctl kill SIGCONT $MDS >/dev/null 2>&1
  MDS_FROZEN=0
}
trap 'mds_thaw' EXIT
trap 'mds_thaw; exit 1' HUP INT TERM
spot_list() { "$PB" -c "Print :Exclusions" "$VC" 2>/dev/null | /usr/bin/sed -e '1d' -e '$d' -e 's/^ *//'; }
spot_has() { spot_list | /usr/bin/grep -qxF "$1"; }
mds_freeze() { MDS_FROZEN=1; /bin/launchctl kill SIGSTOP $MDS >/dev/null 2>&1; }
mds_restart() {
  /bin/launchctl kill SIGKILL $MDS >/dev/null 2>&1 ||
    /bin/launchctl kickstart -k $MDS >/dev/null 2>&1
  mds_thaw                                    # 杀掉或重启都失败时至少别让它一直停着
}
# 一次开机里两次都没留住排除项，就记下 spotlight.failed：之后 7 天内开机不再去冻、杀 mds，
# 到期（或删掉这个文件）再试一次；成功后删记录
SPOT_FAIL="$STATE/spotlight.failed"
spotlight_on() {
  if [ -f "$SPOT_FAIL" ] && [ -z "$(/usr/bin/find "$SPOT_FAIL" -mtime +7 2>/dev/null)" ]; then
    say "Spotlight：上次没留住排除项（$(/bin/cat "$SPOT_FAIL" 2>/dev/null)），7 天内不再重试；想马上重试就删掉 $SPOT_FAIL"
    return 0
  fi
  i=0
  while [ ! -f "$VC" ]; do                    # 首次开机 mds 还没建索引库：等最多 10 分钟，没有就等下次开机
    i=$((i+1)); [ $i -gt 20 ] && { say "Spotlight：还没有 ${VC}，下次开机再加排除"; return 0; }
    /bin/sleep 30
  done
  for try in 1 2; do
    missing=""
    for p in $SPOT_PATHS; do spot_has "$p" || missing="$missing $p"; done
    [ -z "$missing" ] && { /bin/rm -f "$SPOT_FAIL"; return 0; }
    mds_freeze
    "$PB" -c "Print :Exclusions" "$VC" >/dev/null 2>&1 || "$PB" -c "Add :Exclusions array" "$VC"
    for p in $missing; do
      n=$(spot_list | /usr/bin/wc -l | /usr/bin/tr -d ' ')
      "$PB" -c "Add :Exclusions:$n string $p" "$VC" &&
        { /usr/bin/grep -qxF "$p" "$STATE/spotlight.added" 2>/dev/null || echo "$p" >> "$STATE/spotlight.added"; }
    done
    mds_restart
    /bin/sleep 15
    say "Spotlight：排除${missing}（第 $try 次）"
  done
  missing=""
  for p in $SPOT_PATHS; do spot_has "$p" || missing="$missing $p"; done
  [ -z "$missing" ] && { /bin/rm -f "$SPOT_FAIL"; return 0; }
  /bin/date '+%F %T' > "$SPOT_FAIL"
  say "Spotlight：两次都没留住排除项（缺${missing}），7 天内开机不再重试"
}
spotlight_off() {
  [ -s "$STATE/spotlight.added" ] || return 0
  [ -f "$VC" ] || { /bin/rm -f "$STATE/spotlight.added"; return 0; }
  mds_freeze
  while read -r p; do
    n=$(spot_list | /usr/bin/grep -nxF "$p" | /usr/bin/head -1 | /usr/bin/cut -d: -f1)
    [ -n "$n" ] && "$PB" -c "Delete :Exclusions:$((n-1))" "$VC" && say "Spotlight：去掉排除 $p"
  done < "$STATE/spotlight.added"
  mds_restart
  /bin/rm -f "$STATE/spotlight.added" "$SPOT_FAIL"
}

software_update
analytics
if [ "$SPOTLIGHT" = 1 ]; then spotlight_on; else spotlight_off; fi
exit 0
"""

FIRSTLOGIN_SH = r"""#!/bin/sh
# Refract：每个用户首次登录时播种一次的默认值（patches/device/t7001/macos12/impl/rootfs/trim.py 生成）
PATH=/usr/bin:/bin:/usr/sbin:/sbin
VISUAL=@VISUAL@
TRANSPARENCY=@TRANSPARENCY@
SIRI=@SIRI@
WALLPAPER=@WALLPAPER@
DOMAIN=com.refract.firstlogin
MAX_TRIES=5
say() { /usr/bin/logger -t refract-firstlogin "$*"; }
uid=$(/usr/bin/id -u)
[ "$uid" -ge 501 ] || exit 0                  # _mbsetupuser 等系统账户不碰
done_() { [ "$(/usr/bin/defaults read $DOMAIN "$1" 2>/dev/null)" = 1 ]; }
mark() { /usr/bin/defaults write $DOMAIN "$1" -bool true; }
# 失败计数：同一项失败 MAX_TRIES 次就放弃（记成做过），免得每次登录都重试
fail() {
  n=$(/usr/bin/defaults read $DOMAIN "$1Tries" 2>/dev/null || echo 0); n=$((n+1))
  /usr/bin/defaults write $DOMAIN "$1Tries" -int $n
  if [ $n -ge $MAX_TRIES ]; then say "${1}：失败 $n 次，放弃"; mark "$1"; else rc=1; fi
}
rc=0

# 等本用户的设置助理结束（最多 15 分钟）：用户在面板里的选择不要盖掉这里的默认值
i=0
while /usr/bin/pgrep -U "$uid" -x "Setup Assistant" >/dev/null 2>&1 && [ $i -lt 90 ]; do
  /bin/sleep 10; i=$((i+1))
done

if [ "$SIRI" = 1 ] && ! done_ Siri; then
  if /usr/bin/defaults write com.apple.assistant.support "Assistant Enabled" -bool false &&
     /usr/bin/defaults write com.apple.Siri StatusMenuVisible -bool false &&
     /usr/bin/defaults write com.apple.Siri UserHasDeclinedEnable -bool true; then
    mark Siri; say "Siri：已关"
  else fail Siri; fi
fi

# 触摸滚动线性跟手：关掉滚轮式滚动加速（-1，同"系统设置"里鼠标滚动加速的关闭值；本机只有触摸屏）。
# 上机实测：不关时划得稍快内容就飞出去，hidutil 临时设 -1 后明显变准
if ! done_ ScrollAccel; then
  if /usr/bin/defaults write -g com.apple.scrollwheel.scaling -float -1; then
    mark ScrollAccel; say "滚动加速：已关（下次登录生效）"
  else fail ScrollAccel; fi
fi

if [ "$TRANSPARENCY" = 1 ] && ! done_ ReduceTransparency; then
  /usr/bin/defaults write com.apple.universalaccess reduceTransparency -bool true 2>/dev/null
  if [ "$(/usr/bin/defaults read com.apple.universalaccess reduceTransparency 2>/dev/null)" = 1 ]; then
    mark ReduceTransparency; say "减少透明度：已开（下次登录完全生效）"
  else say "减少透明度：写不进 com.apple.universalaccess"; fail ReduceTransparency; fi
fi

if [ "$VISUAL" = 1 ] && ! done_ Wallpaper; then
  pic=$WALLPAPER
  if [ ! -f "$pic" ]; then
    pic=$(/bin/ls "/System/Library/Desktop Pictures/Solid Colors/"*.png 2>/dev/null | /usr/bin/head -1)
  fi
  if [ -z "$pic" ]; then
    say "墙纸：系统卷上找不到静态图"; mark Wallpaper
  else
    i=0
    until /usr/bin/pgrep -U "$uid" -x Dock >/dev/null 2>&1; do
      i=$((i+1)); [ $i -gt 60 ] && break; /bin/sleep 2
    done
    /bin/sleep 5
    # NSWorkspace 直接设（JXA 的 ObjC 桥，不走 Apple 事件，不触发"控制 System Events"的授权弹窗）
    out=$(/usr/bin/osascript -l JavaScript - "$pic" 2>&1 <<'JS'
ObjC.import('AppKit');
function run(argv) {
  var ws = $.NSWorkspace.sharedWorkspace, url = $.NSURL.fileURLWithPath(argv[0]);
  var screens = $.NSScreen.screens, ok = screens.count > 0;
  for (var i = 0; i < screens.count; i++) {
    var s = screens.objectAtIndex(i);
    ws.setDesktopImageURLForScreenOptionsError(url, s, $({}), null);
    var now = ws.desktopImageURLForScreen(s);
    ok = ok && !now.isNil() && now.path.js === argv[0];
  }
  return ok ? 'ok' : 'fail';
}
JS
)
    if [ "$out" = ok ]; then mark Wallpaper; say "墙纸：$pic"
    else say "墙纸：设置失败（${out}）"; fail Wallpaper; fi
  fi
fi
exit $rc
"""


def trim_script(flags):
    return (TRIM_SH.replace("@SOFTWARE_UPDATE@", _flag(flags["trim_software_update"]))
            .replace("@SPOTLIGHT@", _flag(flags["trim_spotlight_content"]))
            .replace("@ANALYTICS@", _flag(flags["trim_analytics_submission"]))
            .replace("@STATE@", STATE))


def firstlogin_script(flags, picture):
    return (FIRSTLOGIN_SH.replace("@VISUAL@", _flag(flags["visual_defaults"]))
            .replace("@TRANSPARENCY@", _flag(flags.get("reduce_transparency", False)))
            .replace("@SIRI@", _flag(flags["trim_siri_suggestions"]))
            .replace("@WALLPAPER@", _sh_quote(picture)))


def trim_job():
    return dict(Label="com.refract.trim", ProgramArguments=["/bin/sh", "/" + TRIM_SCRIPT],
                RunAtLoad=True, ProcessType="Background", LowPriorityIO=True,
                StandardOutPath="/private/var/log/refract-trim.log",
                StandardErrorPath="/private/var/log/refract-trim.log")


def firstlogin_job():
    # 有项目失败（rc=1）时 launchd 过 2 分钟再跑；做完或放弃后退出码 0，不再拉起
    return dict(Label="com.refract.firstlogin-defaults", ProgramArguments=["/bin/sh", "/" + FIRSTLOGIN_SCRIPT],
                RunAtLoad=True, KeepAlive={"SuccessfulExit": False}, ThrottleInterval=120,
                ProcessType="Background", LimitLoadToSessionType=["Aqua"])


def per_user(flags):
    """要不要装首次登录代理：总要装（关滚动加速是触摸屏必需的，不受开关控制）。"""
    return True


def _write(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def build(ctx):
    """返回 (覆盖层根目录, 报告)。报告：{开关: dict(on, jobs=[Label…], missing=[…])}，另有 wallpaper。"""
    cached = getattr(ctx, "_refract_trim", None)
    if cached:
        return cached
    work = Path(ctx.wk("macos-trim"))
    root = work / "root"
    shutil.rmtree(work, ignore_errors=True)
    root.mkdir(parents=True)
    mac = Path(ctx.mount_userland())
    flags = enabled(ctx)
    report = {}
    for name, spec in JOBS.items():
        found, missing = find_jobs(mac, spec, group=name)
        write_jobs(root, mac, found, flags[name])
        report[name] = dict(on=flags[name], jobs=[label or rel for rel, label in found], missing=missing)
        state = "停用" if flags[name] else "保持原版（覆盖之前装过的 Disabled 副本）"
        log.log(f"trim {name}：{state} {', '.join(report[name]['jobs']) or '（系统盘上一个都没找到）'}")
        if missing:
            log.log(f"trim {name}：系统盘上没有 {', '.join(missing)}，跳过")
    # 开机任务始终装：组关掉后要靠它按记录恢复原值
    _write(root / TRIM_SCRIPT, trim_script(flags).encode(), 0o755)
    _write(root / TRIM_PLIST, plistlib.dumps(trim_job()), 0o644)
    picture = wallpaper(mac) if flags["visual_defaults"] else ""
    if flags["visual_defaults"] and not picture:
        log.warn(f"trim visual_defaults：{DESKTOP_PICTURES} 里找不到静态图，首次登录时再在纯色图里找")
    if per_user(flags):
        _write(root / FIRSTLOGIN_SCRIPT, firstlogin_script(flags, picture).encode(), 0o755)
        _write(root / FIRSTLOGIN_PLIST, plistlib.dumps(firstlogin_job()), 0o644)
    report["wallpaper"] = picture
    for name in ("trim_spotlight_content", "trim_analytics_submission", "visual_defaults"):
        report[name] = dict(on=flags[name])
    ctx._refract_trim = (root, report)
    return root, report


def cdhashes(ctx):
    """信任缓存用：层里没有 Mach-O。"""
    return []
