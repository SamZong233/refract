"""Touch ID 录入：让 TouchID.prefPane 用 AuthToken 替 CredentialSet（路线④）。

A8X 的 iOS sepOS 录入命令 EnrollMode(3) 的 authData 只认 type 1(AuthToken)，拒 type 0
(CredentialSet，macOS 面板默认走的 LAContext externalizedContext → 0x101)。AuthToken 得由
AKS 用登录明文现算（AppleKeyStore selector 0x26），且内核按 audit session(asid) 校验——只有
GUI 会话里的进程(面板本身、它 spawn 的子进程)才算得出，全局守护进程 biometrickitd 的 asid 不对。

做法（都在用户态，不碰 DSC/内核）：
  1. bkenrollfix.dylib 注入面板宿主(系统偏好设置)，方法交换
     -[BiometricKitUI getEnrollUIViewController:bundleName:] 拿到真实 enrollVC 类，再交换它的
     setProperty:forKey:：见 key==@"credset" 时从 enrollVC.delegate(=持明文 ctp 的 controller)
     取登录明文，spawn refract-bktok 生成 16 字节 AuthToken，改成 setProperty:token forKey:@"authtoken"。
     BKUI 的 _startEnroll 见 credset 空、authtoken 有值 → 走 BKOptionEnrollWithAuthToken。
  2. refract-bktok：已签 keystore.auth-token 的小工具，stdin 读明文、stdout 出令牌；
     面板在 GUI 会话里 spawn 它，继承正确的 asid。
  3. refract-kbtoken + LaunchDaemon com.refract.kbtoken：开机后给设备钥匙包（systembag）设随机口令，之后常驻
     看门狗。SEP 至少录过一个指纹才发解锁令牌：还没录指纹时（首次开机）kbtoken 不设口令、常驻等录入
     （bioutil -c -s 每分钟数一次），录入后自动设，不用手动重启任务。看门狗：令牌用掉/丢了就"锁上设备包再用口令解开"重发（不改口令），不行才清口令重设（每次开机限次）；
     锁定在用户用密码解锁后复位（限速）。A8X 的 iOS sepOS 只有设备包有口令才发 Touch ID 解锁令牌，
     否则匹配时 SEP 报 FingerOnTokenExpired。口令明文在 /private/var/db/refract-kbtoken（0600 root）；
     改过的包会不会被原生代码存回磁盘没有上机证实。
     双系统风险（issue #34）：iPadOS 等其他系统与 macOS 共用 effaceable BAG1，原生保存设备包时可能 ROLL 掉 BAG1，
     另一个系统的 Data 从此解不开。未能上机证实，所以保守处理：见 kbtoken_policy()——单系统安装才自动开启；
     双系统要显式开启（环境变量 REFRACT_KBTOKEN_DUALBOOT=1，风险自负）。没开时不写
     /usr/libexec/refract-kbtoken.allow，也不装新的 launchd 任务；Touch ID 能录入，解锁不可用（loginwindow 提示
     输入密码），密码登录照常，面板第一次打开时 bkenrollfix 弹说明。
     旧安装留在 Data 卷上的 com.refract.kbtoken 任务仍会拉起新的 kbtoken：它见没有 allow 文件就只做清理，
     绝不改口令（设备包无口令时把旧口令文件改名为 .stale、删掉旧任务；设备包还带旧口令时只在上锁时用旧口令解开）。
     清回无口令是手动命令 `refract-kbtoken --clear-passcode --confirm`（同样有 issue #34 风险），见 kbtoken.c。
     配套：biometrickit.py 给 GetSKSLockState 补上位 9（0x200，其余如实上报）、touchid_unlock.py 让
     锁屏不锁用户钥匙包（匹配成功后 pam_aks 的 lastatus 要求包是解开的；A8X 的 SEP 解不开 macOS 的用户包）。
  4. 给 TouchID.prefPane 的 arm64e 切片插一条弱依赖 LC_LOAD_WEAK_DYLIB 指向该 dylib（弱：dylib
     缺失时面板照常打开，只是不改写，不至于打不开面板）。这步是 userland 的 FIXUP。

两个新二进制编纯 arm64（宿主经 as_arm64_process 实际按 arm64 进程跑，纯 arm64 无 PAC 指令、架构精确
匹配，免去 arm64e.rewrite）；并入 TrustCache、装到系统卷 /usr/libexec，随收尾部署。
相关：[[macos12-touchid]]、biometrickit.py（EnrollMode/SU 那层）。
"""
import hashlib
import json
import shutil
import struct
import subprocess
from pathlib import Path

from core.context import REPO
from patches.system.macos12.impl.rootfs import ios_binary

SRC_DIR = Path(REPO) / "tools/touchid_enroll"
DYLIB_PATH = "/usr/libexec/bkenrollfix.dylib"          # 面板弱依赖指向这里，dylib 的 install_name 也用它
BKTOK_PATH = "/usr/libexec/refract-bktok"              # 与 bkenrollfix.m 里的 kBktokPath 一致
DYLIB_REL = "usr/libexec/bkenrollfix.dylib"
BKTOK_REL = "usr/libexec/refract-bktok"
PREFPANE_REL = ("System/Library/PreferencePanes/TouchID.prefPane/Contents/MacOS/TouchID")

BKTOK_ENT = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
             b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
             b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
             b'<plist version="1.0"><dict>'
             b'<key>com.apple.keystore.auth-token</key><true/>'
             # keystore.device：bktok 只调 selector 0x26（句柄 -3），离线确认不了 AppleSEPKeyStore 是否也查这一项；
             # 上游实测可用的配置带着它。amfi_get_out_of_my_way=1 下 entitlement 拦不住本地用户（可自签），
             # 去掉没有实际安全收益，先保留，上机确认录入不需要后再去
             b'<key>com.apple.keystore.device</key><true/>'
             b'<key>com.apple.security.iokit-user-client-class</key>'
             b'<array><string>AppleKeyStoreUserClient</string></array>'
             b'</dict></plist>\n')

KBTOKEN_REL = "usr/libexec/refract-kbtoken"
KBTOKEN_ENT = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
               b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
               b'"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
               b'<plist version="1.0"><dict>'
               b'<key>com.apple.keystore.device</key><true/>'
               b'<key>com.apple.security.iokit-user-client-class</key>'
               b'<array><string>AppleKeyStoreUserClient</string><string>AppleBiometricServicesUserClient</string></array>'
               b'</dict></plist>\n')
KBTOKEN_PLIST = "/mnt6/Library/LaunchDaemons/com.refract.kbtoken.plist"
KBTOKEN_DAEMON = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                  '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                  '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                  '<plist version="1.0"><dict>'
                  '<key>Label</key><string>com.refract.kbtoken</string>'
                  '<key>ProgramArguments</key><array><string>/usr/libexec/refract-kbtoken</string></array>'
                  # 放弃/未开启时 kbtoken exit 0：不再拉起（崩溃仍会重拉，改口令次数由 kbtoken 按开机累计限额）；
                  # 等指纹录入时 kbtoken 自己常驻，不靠这里重拉
                  '<key>RunAtLoad</key><true/>'
                  '<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>'
                  '<key>ThrottleInterval</key><integer>30</integer>'
                  '</dict></plist>\n')
KBTOKEN_ALLOW = "/mnt6/usr/libexec/refract-kbtoken.allow"   # 与 kbtoken.c 的 ALLOW_FILE 对应（系统卷）
KBTOKEN_OPT_IN = "REFRACT_KBTOKEN_DUALBOOT"

def insert_load_dylib(data):
    """FIXUP：给（已取 arm64e 薄切片的）TouchID 插一条弱依赖，指向 bkenrollfix.dylib。"""
    ios_binary.insert_weak_dylib(data, DYLIB_PATH, "TouchID")


FIXUPS = {PREFPANE_REL: insert_load_dylib}


def _sdk():
    return subprocess.run(["xcrun", "--sdk", "macosx", "--show-sdk-path"],
                          check=True, capture_output=True, text=True).stdout.strip()


def build(ctx):
    """返回 (覆盖系统卷的目录, [cdhash])；按源码+本文件哈希缓存。"""
    from core import log
    root = Path(ctx.wk("macos-touchid/layer"))
    report = root.parent / "layer.json"
    srcs = sorted(SRC_DIR.glob("*.c")) + sorted(SRC_DIR.glob("*.m"))
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in srcs) +
                            Path(__file__).read_bytes()).hexdigest()
    if root.exists() and report.exists() and json.loads(report.read_text())["src"] == digest:
        return root, json.loads(report.read_text())["cdhashes"]
    if root.exists():
        shutil.rmtree(root)
    sdk = _sdk()
    bktok = root / BKTOK_REL
    dylib = root / DYLIB_REL
    bktok.parent.mkdir(parents=True)
    # -mcpu=apple-a8：A8X 没有 LSE（kbtoken 用了 C11 原子操作），默认的 arm64 目标会生成 LSE 指令
    common = ["clang", "-isysroot", sdk, "-arch", "arm64", "-mcpu=apple-a8", "-mmacosx-version-min=12.0", "-O1"]
    subprocess.run([*common, str(SRC_DIR / "bktok.c"), "-framework", "IOKit",
                    "-o", str(bktok)], check=True)
    subprocess.run([*common, "-fobjc-arc", "-dynamiclib", "-install_name", DYLIB_PATH,
                    str(SRC_DIR / "bkenrollfix.m"), "-framework", "Foundation", "-framework", "AppKit",
                    "-o", str(dylib)], check=True)
    kbtoken = root / KBTOKEN_REL
    subprocess.run([*common, str(SRC_DIR / "kbtoken.c"), "-framework", "IOKit", "-framework", "CoreFoundation", "-o", str(kbtoken)], check=True)
    bktok.chmod(0o755)
    dylib.chmod(0o755)
    kbtoken.chmod(0o755)
    cdhashes = [ios_binary.sign(bktok, entitlements=BKTOK_ENT, identifier="com.refract.bktok"),
                ios_binary.sign(dylib, identifier="com.refract.bkenrollfix"),
                ios_binary.sign(kbtoken, entitlements=KBTOKEN_ENT, identifier="com.refract.kbtoken")]
    for d in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        d.chmod(0o755)
    report.write_text(json.dumps({"src": digest, "cdhashes": cdhashes}) + "\n")
    log.log(f"Touch ID 录入层：bktok {cdhashes[0]} / dylib {cdhashes[1]} / kbtoken {cdhashes[2]}")
    return root, cdhashes


def cdhashes(ctx):
    """信任缓存用：[(cdhash, 类型)]。"""
    return [(h, 2) for h in build(ctx)[1]]


def kbtoken_policy(ctx):
    """(是否开启 kbtoken, 原因)。设备上还有别的系统（保留原生 iPadOS 的 Data，或系统记录里有其他系统）
    就算双系统：默认不开，因为 kbtoken 改设备包可能 ROLL 共用的 BAG1（issue #34）。判断不了也按双系统处理。
    显式开启：环境变量 REFRACT_KBTOKEN_DUALBOOT=1，或目标里 "touchid_kbtoken_dualboot": True。"""
    import os
    if os.environ.get(KBTOKEN_OPT_IN) == "1" or ctx.t.get("touchid_kbtoken_dualboot") is True:
        return True, "显式开启"
    slot = getattr(ctx, "slot", None)
    if not slot:
        return False, "没有系统记录，无法确认是单系统"
    try:
        from core import slots
        from core.slots_cli import state_path
        native_data = slots.ORIGINAL_SLICES[1]
        if slot["data"] != native_data:
            return False, f"原生 {slots.NATIVE} 的 Data（s{native_data}）还在：双系统"
        others = sorted(sid for sid in slots.load_state(state_path())["systems"] if sid != slot["id"])
        if others:
            return False, f"设备上还有其他系统 {', '.join(others)}：双系统"
    except Exception as exc:                         # noqa: BLE001  判断不了就按双系统
        return False, f"无法确认是单系统（{exc}）"
    return True, "单系统（覆盖原生系统、没有其他系统）"


def install(ctx):
    from core import log
    layer, _ = build(ctx)
    ctx.ssh.deploy_path(str(layer), "/mnt6", uid=0, gid=0)
    enabled, reason = kbtoken_policy(ctx)
    if enabled:
        log.log(f"Touch ID 设备包口令（kbtoken）：开启——{reason}")
        ctx.ssh.sh(f"mkdir -p /mnt6/Library/LaunchDaemons && cat > {KBTOKEN_PLIST} && "
                   f"/usr/sbin/chown 0:0 {KBTOKEN_PLIST} && chmod 644 {KBTOKEN_PLIST}",
                   data=KBTOKEN_DAEMON.encode())
        # 内容决定运行时检查（kbtoken.c passcode_change_allowed）：只有显式开启写 dualboot，放行双系统；
        # 自动判定的单系统写 single，运行时仍逐次检查容器里没有别的系统，之后加了系统就自动停手（C-04）。
        mode = "dualboot" if reason == "显式开启" else "single"
        ctx.ssh.sh(f"umask 022; printf '{mode}\\n' > {KBTOKEN_ALLOW} && /usr/sbin/chown 0:0 {KBTOKEN_ALLOW} && chmod 644 {KBTOKEN_ALLOW}")
    else:
        log.log(f"Touch ID 设备包口令（kbtoken）：不开启——{reason}。指纹可录入，Touch ID 解锁不可用，密码登录不受影响；"
                f"确认要在双系统上冒 BAG1 被换掉的风险（issue #34）时设 {KBTOKEN_OPT_IN}=1 重新安装")
        # 只删得到系统卷上的暂存；Data 卷上旧安装留下的任务由 kbtoken 自己在开机时清理（见 kbtoken.c 的 legacy_mode）
        ctx.ssh.sh(f"rm -f {KBTOKEN_PLIST} {KBTOKEN_ALLOW}")
