"""屏幕键盘：J81 没有实体键盘，Language Chooser、设置助理、登录窗口和桌面都要用。

tools/oobe_keyboard/ 编出一个程序 refract-osk，三种用法：LoginWindow 会话的 agent（--login）键盘一直显示，登录窗口
输密码用；Aqua 会话的 agent（--desktop）在设置助理期间同样一直显示，设置完成后的桌面上由菜单栏的键盘
按钮开关、登录时恢复上次的开关状态（菜单栏按钮用不了时换成可拖动的浮动圆按钮），锁屏时自动显示在锁屏
界面上方；面板置顶、不抢焦点，点键用 CGEventPost 发给前台。LaunchDaemon 以 root 跑 --grant，每次开机在系统 TCC 库给它授权 PostEvent（没有授权
事件被 WindowServer 丢掉；ramdisk 上 TCC 库还没建，只能开机后由 tccd 建好再写），设置完成前守着控制台用户：
设置助理以 _mbsetupuser 登录后 launchd 不按 RunAtLoad 拉起 agent，由它 kickstart。程序在系统卷 /usr/libexec，
并入 TrustCache；plist 写系统卷 /Library，收尾随 firmlink 目录搬进 Data。

MENU_BAR_ALWAYS_VISIBLE：键盘入口在菜单栏，默认让菜单栏常显（不自动隐藏、全屏 App 里也显示）。守护进程和
桌面 agent 带 --menubar，各自经 cfprefsd 写一次默认值（所有用户 /Library/Preferences/.GlobalPreferences.plist、
用户自己的全局域），已有值的不动、只写一次，之后用户的选择一律保留。不直接往层里放 .GlobalPreferences.plist：
收尾搬进 Data 时会盖掉模板里的同名文件。还原：系统偏好设置 → 程序坞与菜单栏，勾上"自动隐藏和显示菜单栏"/"在全屏
幕下自动隐藏和显示菜单栏"；或 defaults delete -g AppleMenuBarVisibleInFullscreen（及 _HIHideMenuBar），
sudo defaults delete /Library/Preferences/.GlobalPreferences 同名两个键，重新登录生效。

Language Chooser 的 +systemHasKeyboard 先看 NVRAM lca_ignore_keyboard / lca_has_keyboard，再数蓝牙 HID
键盘；没有就停在"连接键盘"配对界面。lca_has_keyboard 被内核钩子 hk_nvram_perm 拦成 KernelOnly（防
NVRAM 写满），所以改程序：数键盘那次调用换成返回 1。
"""
import hashlib
import json
import shutil
import struct
import subprocess
from pathlib import Path

from core.context import REPO
from patches.system.macos12.impl.rootfs import ios_binary

SRC_DIR = Path(REPO) / "tools/oobe_keyboard"
MENU_BAR_ALWAYS_VISIBLE = True    # False：不改菜单栏的系统默认值（浮动按钮兜底照常）
MENUBAR_ARG = "<string>--menubar</string>" if MENU_BAR_ALWAYS_VISIBLE else ""
BINARY = "usr/libexec/refract-osk"
PLIST = ('<?xml version="1.0" encoding="UTF-8"?>\n'
         '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
         '<plist version="1.0"><dict><key>Label</key><string>{label}</string>'
         '<key>ProgramArguments</key><array><string>/' + BINARY + '</string>{args}</array>'
         '<key>RunAtLoad</key><true/>{extra}</dict></plist>\n')
AGENT_EXTRA = ('<key>LimitLoadToSessionType</key><string>{}</string><key>ProcessType</key><string>Interactive</string>'
               '<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>')
LOGIN_AGENT = ("Library/LaunchAgents/com.refract.osk-login.plist",
               PLIST.format(label="com.refract.osk-login", args="<string>--login</string>",
                            extra=AGENT_EXTRA.format("LoginWindow")))
AGENT = ("Library/LaunchAgents/com.refract.osk.plist",
         PLIST.format(label="com.refract.osk", args="<string>--desktop</string>" + MENUBAR_ARG,
                      extra=AGENT_EXTRA.format("Aqua")))
DAEMON = ("Library/LaunchDaemons/com.refract.osk-grant.plist",
          PLIST.format(label="com.refract.osk-grant", args="<string>--grant</string>" + MENUBAR_ARG, extra=""))


KEYBOARD_COUNT = 0x1000119a0 - 0x100000000       # +systemHasKeyboard：bl _IOBluetoothNumberOfKeyboardHIDDevices
KEYBOARD_OLD, KEYBOARD_NEW = 0x940020A0, 0xD2800020   # → mov x0, #1


def language_chooser(data):
    if struct.unpack_from("<I", data, KEYBOARD_COUNT)[0] != KEYBOARD_OLD:
        raise ValueError("Language Chooser 不是 21G115 版本")
    struct.pack_into("<I", data, KEYBOARD_COUNT, KEYBOARD_NEW)


FIXUPS = {"System/Library/CoreServices/Language Chooser.app/Contents/MacOS/Language Chooser": language_chooser}


def build(ctx):
    """返回 (覆盖到系统卷的目录, [cdhash])；按源码和本文件的哈希缓存。"""
    root = Path(ctx.wk("macos-osk/layer"))
    report = root.parent / "layer.json"
    sources = sorted(SRC_DIR.glob("*.m"))
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(SRC_DIR.glob("*.[mh]")))
                            + Path(__file__).read_bytes()).hexdigest()    # 源码、头文件或编译参数变了就重建
    if root.exists() and report.exists() and json.loads(report.read_text())["src"] == digest:
        return root, json.loads(report.read_text())["cdhashes"]
    if root.exists():
        shutil.rmtree(root)
    binary = root / BINARY
    binary.parent.mkdir(parents=True)
    sdk = subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"], check=True, capture_output=True,
                         text=True).stdout.strip()
    subprocess.run(["clang", "-isysroot", sdk, "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O2",
                    "-fobjc-arc",   # A8X：同 t7001 ipados.CLANG_A8（系统层不反向 import 机型层）
                    *map(str, sources), "-framework", "Cocoa", "-framework", "Carbon", "-framework", "Security",
                    "-framework", "SystemConfiguration", "-framework", "QuartzCore", "-framework", "CoreText",
                    "-lsqlite3",
                    # 登录前（登录窗口）SkyLight 只放行带这个空段的程序新建 WindowServer 连接（SecurityAgent 同样带）；
                    # 没有它窗口能显示，但发按键时建事件连接被拒（"not permitted to connect ... before login"）
                    "-Wl,-sectcreate,__CGPreLoginApp,__cgpreloginapp,/dev/null",
                    "-o", str(binary)], check=True)
    binary.chmod(0o755)
    cdhashes = [ios_binary.sign(binary, identifier="com.refract.osk")]
    for rel, text in (LOGIN_AGENT, AGENT, DAEMON):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
        (root / rel).chmod(0o644)
    for d in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        d.chmod(0o755)                    # deploy_path 会把目录权限带到卷上（含卷根）
    report.write_text(json.dumps({"src": digest, "cdhashes": cdhashes}) + "\n")
    return root, cdhashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]


def install(ctx):
    layer, _ = build(ctx)
    # 留下设备端旧程序，ramdisk 写系统卷时可随时回滚。全新安装时旧程序还不存在，跳过备份，不能让整条命令失败。
    src, bak = f"/mnt6/{BINARY}", f"/mnt6/{BINARY}.refract-backup"
    ctx.ssh.sh(f'if [ -e {src} ] && [ ! -e {bak} ]; then /bin/cp -p {src} {bak}; fi')
    ctx.ssh.deploy_path(str(layer), "/mnt6", uid=0, gid=0)
