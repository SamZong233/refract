"""iOS 16 palera1n rootless bootstrap 部署（只动 Data16）。

把 procursus bootstrap-ssh 解到 Data16 的 jb/（/var/jb ← /private/var/jb），生成本机 SSH 密钥对
（私钥 state/<设备>/ios16-ssh/id_ed25519；设备上 sshd 只听 127.0.0.1:44、只认密钥，USB 用 iproxy 2244 44），
写入开机初始化脚本（每次开机经 /usr/libexec/refract-paleinfo 从内核导出 paleinfo）。System16 的 launchd.plist 由 launchd_cache 注入开机任务。
"""
import io
import plistlib
import subprocess
import tarfile
import tempfile
from pathlib import Path

from core import target
from patches.device.t7000.ios16.impl.rootfs.common import OUT, REPO, put

DOWNLOADS = REPO / "ipsw/cache/ios15-rootless"
BOOTSTRAP_TAR = DOWNLOADS / "bootstrap-ssh-iphoneos-arm64.tar.zst"
KEYDIR = Path(target.state_dir()) / "ios16-ssh"
OFFLINE_DEBS = ("dhinakg-keyring_2023.04.02_all.deb", "libkrw0-tfp0_1.1.1_iphoneos-arm64.deb",
                "libxo0_1.4.0_iphoneos-arm64.deb")
# SSH：refract 自己的 sshd 任务，只听 127.0.0.1:44、只认公钥（照 15 rootful 的 dropbear :44）。
# 上游 com.openssh.sshd（22、所有网卡、可密码）在 bootstrap-init.sh 里停用。
SSH_LABEL = "com.refract.ios16.sshd"
SSH_PLIST = "/var/jb/.refract/sshd.plist"
# 包升级守护（C-09）：openssh-server 升级时 postinst 会 `launchctl load -w` 上游任务（-w 还清掉 disable），
# 22 端口要到下次开机 bootstrap-init.sh 再跑才关。WatchPaths 任务在上游 plist 或 dpkg 状态文件变化时
# 把它重新 disable + bootout；触发时 postinst 可能还没跑，所以先处理一次再每 5 秒复查，共 2 分钟。
# 不用 dpkg 的 post-invoke 钩子：不改包管理器行为，钩子出错也不会让 dpkg 失败。
GUARD_LABEL = "com.refract.ios16.sshd-guard"
GUARD_PLIST = "/var/jb/.refract/sshd-guard.plist"
GUARD_SCRIPT = "/var/jb/.refract/sshd-guard.sh"
GUARD_SH = """\
#!/var/jb/bin/sh
# refract：包安装/升级后把上游 com.openssh.sshd（22 端口、所有网卡、可密码）重新停用（C-09）
PATH=/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH
/var/jb/usr/bin/launchctl disable system/com.openssh.sshd 2>/dev/null || true
i=0
while [ "$i" -lt 24 ]; do
    if /var/jb/usr/bin/launchctl print system/com.openssh.sshd >/dev/null 2>&1; then
        /var/jb/usr/bin/launchctl disable system/com.openssh.sshd 2>/dev/null || true
        /var/jb/usr/bin/launchctl bootout system/com.openssh.sshd 2>/dev/null || true
        echo "$(date '+%F %T') refract: 上游 sshd 被包安装重新加载，已再次停用"
    fi
    i=$((i + 1))
    sleep 5
done
exit 0
"""


def _guard_job():
    return {
        "Label": GUARD_LABEL,
        "ProgramArguments": ["/var/jb/bin/sh", GUARD_SCRIPT],
        "UserName": "root", "RunAtLoad": False,
        "WatchPaths": ["/var/jb/Library/LaunchDaemons/com.openssh.sshd.plist", "/var/jb/Library/dpkg/status"],
        "StandardOutPath": "/var/jb/var/log/refract-sshd-guard.log",
        "StandardErrorPath": "/var/jb/var/log/refract-sshd-guard.log",
    }



def _sshd_job():
    # 命令行 -o 优先于 sshd_config（sshd 取第一个得到的值）
    return {
        "Label": SSH_LABEL,
        "ProgramArguments": ["/var/jb/usr/sbin/sshd", "-D", "-e",
                             "-o", "ListenAddress=127.0.0.1:44",
                             "-o", "PasswordAuthentication=no",
                             "-o", "KbdInteractiveAuthentication=no",
                             "-o", "PermitRootLogin=prohibit-password",
                             "-o", "AuthenticationMethods=publickey",
                             "-o", "StrictModes=yes"],
        "UserName": "root", "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": "/var/jb/var/log/refract-sshd.log",
        "StandardErrorPath": "/var/jb/var/log/refract-sshd.log",
    }

def _ensure_keys():
    KEYDIR.mkdir(parents=True, exist_ok=True)
    private = KEYDIR / "id_ed25519"
    if not private.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "refract-ios16-rootless",
             "-f", str(private)],
            check=True, capture_output=True
        )
        private.chmod(0o600)
    return private, private.with_suffix(".pub")


def _bootstrap_init_sh(pubkey_text):
    return """\
#!/var/jb/bin/sh
# refract iOS 16 rootless 首次启动初始化——由 com.refract.ios16.bootstrap LaunchDaemon 调用
set -u
PATH=/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH HOME=/var/jb/var/root TMPDIR=/var/tmp NO_PASSWORD_PROMPT=1

echo 'refract ios16: bootstrap-init start'

# paleinfo：照 15 由内核 AMFI 私有调用 0x1000 实时导出（kslide 是本次开机的真值）；导出失败就不留文件，不伪造
mkdir -p /var/jb/.palera1n
rm -f /var/jb/.palera1n/paleinfo
if /usr/libexec/refract-paleinfo --export; then
    cp /private/var/run/refract-paleinfo /var/jb/.palera1n/paleinfo && chmod 600 /var/jb/.palera1n/paleinfo
else
    echo 'refract ios16: paleinfo export failed'
fi

# 上游 prep_bootstrap.sh 只需跑一次（跑完会删掉自己）；与 iOS 15 一样去掉其中启动 openssh 的那行，
# sshd 由下面统一加载
if [ -f /var/jb/prep_bootstrap.sh ]; then
    echo 'refract ios16: prep_bootstrap'
    ln -sf ../libexec/sudo/libsudo_util.0.dylib /var/jb/usr/lib/libsudo_util.0.dylib
    mkdir -p /var/jb/.refract
    sed 's|^/var/jb/Library/dpkg/info/openssh-server.extrainst_ install $|# refract: sshd loaded by bootstrap-init|' \\
        /var/jb/prep_bootstrap.sh > /var/jb/.refract/prep-bootstrap-deferred-ssh.sh
    /var/jb/bin/sh /var/jb/.refract/prep-bootstrap-deferred-ssh.sh || echo 'refract ios16: prep_bootstrap failed (continuing)'
    rm -f /var/jb/prep_bootstrap.sh
fi

mkdir -p /var/jb/var/empty /var/jb/var/run /var/jb/var/log
chmod 0755 /var/jb/var/empty

# SSH 主机密钥（原本由 com.openssh.sshd 的 sshd-keygen-wrapper 生成；该任务已停用，见下）
/var/jb/usr/bin/ssh-keygen -A

# root 授权密钥（每次确保最新）。对应私钥在主机 state/<设备>/ios16-ssh/id_ed25519
mkdir -p /var/jb/var/root/.ssh
printf '%s\\n' '""" + pubkey_text.strip() + """' > /var/jb/var/root/.ssh/authorized_keys
chown 0:0 /var/jb/var/root/.ssh /var/jb/var/root/.ssh/authorized_keys
chmod 700 /var/jb/var/root/.ssh
chmod 600 /var/jb/var/root/.ssh/authorized_keys

# sshd 权限分离用户
if ! /var/jb/usr/bin/grep -q '^sshd:' /var/jb/etc/master.passwd 2>/dev/null; then
    printf 'sshd:*:574:75::0:0:sshd:/var/jb/var/empty:/var/jb/usr/bin/false\\n' >> /var/jb/etc/master.passwd
    /var/jb/usr/sbin/pwd_mkdb -p /var/jb/etc/master.passwd
fi

# root 不留已知口令：写入 13 位随机 crypt 字符（不对应任何可知密码，等同 15 rootful 的随机口令）。
# 旧版装过的 alpine（/smx7MYTQIi2M）在这里换掉一次
if [ ! -f /var/jb/.refract/ssh-account-hardened ] || /var/jb/usr/bin/grep -q '^root:/smx7MYTQIi2M:' /var/jb/etc/master.passwd; then
    pwhash=$(LC_ALL=C /var/jb/usr/bin/tr -dc 'A-Za-z0-9./' < /dev/urandom | /var/jb/usr/bin/head -c 13)
    [ "${#pwhash}" -eq 13 ] || pwhash='*'
    /var/jb/usr/bin/sed -i "s|^root:[^:]*:|root:$pwhash:|" /var/jb/etc/master.passwd
    unset pwhash
    /var/jb/usr/sbin/pwd_mkdb -p /var/jb/etc/master.passwd
    mkdir -p /var/jb/.refract && : > /var/jb/.refract/ssh-account-hardened
fi

# SSH：只听 127.0.0.1:44、只认密钥（照 15 rootful）。上游 com.openssh.sshd 在 22 端口听所有网卡、
# 允许密码登录，停用并卸掉；主机经 USB 登录：iproxy 2244 44，再
# ssh -i state/<设备>/ios16-ssh/id_ed25519 -p 2244 root@127.0.0.1
/var/jb/usr/bin/launchctl disable system/com.openssh.sshd 2>/dev/null || true
/var/jb/usr/bin/launchctl bootout system/com.openssh.sshd 2>/dev/null || true
if ! /var/jb/usr/bin/launchctl print system/""" + SSH_LABEL + """ >/dev/null 2>&1; then
    echo 'refract ios16: loading loopback sshd'
    /var/jb/usr/bin/launchctl bootstrap system """ + SSH_PLIST + """
fi
# 包升级会在本次开机期间把上游 sshd 重新拉起来，由守护任务再停掉（C-09）
if ! /var/jb/usr/bin/launchctl print system/""" + GUARD_LABEL + """ >/dev/null 2>&1; then
    /var/jb/usr/bin/launchctl bootstrap system """ + GUARD_PLIST + """ 2>/dev/null || true
fi

# Sileo 与依赖：未装时离线安装一次。uicache 只在安装时跑（iOS 15 经验：每次开机重跑会让 Sileo 崩）
if ! dpkg-query -W -f='${Status}' org.coolstar.sileo 2>/dev/null | grep -q 'install ok installed'; then
    echo 'refract ios16: installing offline debs'
    dpkg -i /var/jb/.refract/offline-debs/*.deb || echo 'refract ios16: dpkg -i failed (continuing)'
    dpkg --configure -a || echo 'refract ios16: dpkg --configure failed (continuing)'
    count=0
    while [ "$count" -lt 5 ]; do
        uicache -p /var/jb/Applications/Sileo.app && break
        count=$((count + 1))
        sleep 3
    done
fi

# 越狱开机：跑 rc.d、加载越狱 LaunchDaemons（palera1n 由 launchd hook 在开机早期做，这里由开机脚本补做）；
# refract.py boot --safe-mode（boot-args 带 refract_safe=1）时都跳过，sshd 照常（palera1n 安全模式也保留 sshd）
case " $(sysctl -n kern.bootargs 2>/dev/null) " in
*" refract_safe=1 "*)
    echo 'refract ios16: safe mode, skipping rc.d and LaunchDaemons' ;;
*)
    for script in /var/jb/etc/rc.d/*; do
        if [ -x "$script" ]; then "$script" || echo "refract ios16: $script failed"; fi
    done
    /var/jb/usr/bin/launchctl bootstrap system /var/jb/Library/LaunchDaemons || true
    # 整目录加载会把上游 com.openssh.sshd（22、所有网卡、密码）带起来，再卸掉
    /var/jb/usr/bin/launchctl bootout system/com.openssh.sshd 2>/dev/null || true ;;
esac

echo 'refract ios16: bootstrap-init done'
"""


def _offline_debs():
    """离线包与 15 rootless 相同；Sileo 按 15 的方式一次性 ad-hoc 重签（产物放 rootfs/）。"""
    from patches.lib.palera1n_upstream import artifacts, sileo
    record = artifacts.profile()["artifacts"]["deb_sileo"]
    deb, _ = sileo.prepare(OUT, record, artifacts._zstd())
    return [DOWNLOADS / n for n in OFFLINE_DEBS] + [Path(deb)]


def _upstream_tar():
    """上游成员路径是 ./var/jb/...；在内存里改名为 jb/... 后直接解到 Data 根目录。
    不在本机解压：普通用户落盘会把上游的 root 属主全变成本机 uid（属主/权限原样保留）。"""
    upstream = subprocess.run(["zstd", "-dc", str(BOOTSTRAP_TAR)], check=True, capture_output=True).stdout
    out = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(upstream)) as src, \
            tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as dst:
        for member in src:
            name = member.name[2:] if member.name.startswith("./") else member.name
            if name != "var/jb" and not name.startswith("var/jb/"):
                continue
            member.name = name[len("var/"):]
            if member.islnk():
                link = member.linkname[2:] if member.linkname.startswith("./") else member.linkname
                member.linkname = link[len("var/"):]
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
    return out.getvalue()


def deploy(ctx, rd, mnt):
    """mnt：Data16 挂载点（已 protect 挂载、已初始化）。"""
    jb, state = f"{mnt}/jb", f"{mnt}/.refract-ios16"
    debs = _offline_debs()
    private_key, public_key = _ensure_keys()
    pubkey_text = public_key.read_text().strip()
    rd.sh(f"test -f {mnt}/.refract-ios16-data")
    if rd.sh(f"test -f {state}/bootstrap-ssh-installed && echo yes || true").strip() != b"yes":
        rd.sh(f"umask 022 && mkdir -p {jb} && tar --numeric-owner -xpf - -C {mnt}", data=_upstream_tar(),
              timeout=1800)
    # ramdisk 的 umask 是 0：不显式设，mkdir 建出 0777 目录。/var/jb 本身、etc/refract（root 运行的
    # bootstrap-init.sh）、.refract（root 加载的 sshd.plist、离线 deb）、.palera1n 都要 root:wheel 755，
    # 否则 mobile 用户就能换掉开机以 root 执行的内容（C-03）。已存在的目录（上次部署留下的 0777）也一并改回。
    owned = " ".join(f"{jb}/{d}" for d in ("etc/refract", ".refract", ".refract/offline-debs", ".palera1n"))
    rd.sh(f"umask 022 && mkdir -p {owned} {jb}/var/root/.ssh && "
          f"/usr/sbin/chown 0:0 {jb} {owned} && chmod 755 {jb} {owned}")
    for deb in debs:
        put(rd, deb, f"{jb}/.refract/offline-debs/{deb.name}", 0o644)
    with tempfile.TemporaryDirectory() as tmp:
        files = {"init": (_bootstrap_init_sh(pubkey_text).encode(), f"{jb}/etc/refract/bootstrap-init.sh", 0o755),
                 "keys": ((pubkey_text + "\n").encode(), f"{jb}/var/root/.ssh/authorized_keys", 0o600),
                 "sshd": (plistlib.dumps(_sshd_job(), fmt=plistlib.FMT_XML),
                          f"{mnt}/{SSH_PLIST[len('/var/'):]}", 0o644),
                 "guard_sh": (GUARD_SH.encode(), f"{mnt}/{GUARD_SCRIPT[len('/var/'):]}", 0o755),
                 "guard": (plistlib.dumps(_guard_job(), fmt=plistlib.FMT_XML),
                           f"{mnt}/{GUARD_PLIST[len('/var/'):]}", 0o644)}
        for name, (data, dest, mode) in files.items():
            (Path(tmp) / name).write_bytes(data)
            put(rd, Path(tmp) / name, dest, mode)
    rd.sh(f"/usr/sbin/chown -R 0:0 {jb}/.refract {jb}/var/root/.ssh && chmod 700 {jb}/var/root/.ssh && "
          f"umask 022 && mkdir -p {state} && /usr/sbin/chown 0:0 {state} && chmod 755 {state} && "
          f"touch {state}/bootstrap-ssh-installed && sync")
    rd.sh(f"ls {jb}/usr/sbin/sshd {jb}/Library/LaunchDaemons/com.openssh.sshd.plist")
    return dict(private_key=str(private_key))
