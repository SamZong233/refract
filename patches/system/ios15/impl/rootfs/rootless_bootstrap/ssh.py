"""Rootless OpenSSH setup: refract-owned loopback :44, public-key-only (see SSH model below)."""
import base64
from pathlib import Path
import plistlib
import subprocess

from patches.lib.palera1n_upstream import artifacts as a

# SSH model (mirrors rootful_bootstrap/ssh.py): loopback-only, public-key-only, root
# password random and discarded.
# - The stock procursus job (com.openssh.sshd: port 22, every interface, password auth
#   per sshd_config) is disabled and booted out on every boot; refract runs its own
#   sshd job bound to 127.0.0.1:44 with password / keyboard-interactive auth off.
# - Login over USB only: on the host `iproxy 2244 44`, then
#   `ssh -i <client key> -p 2244 root@127.0.0.1`. The client private key is generated
#   on the host (<prepare out>/ssh/client/id_ed25519, see material()) or is the
#   caller-provided key; its public half is staged at
#   /var/jb/etc/ssh/refract-authorized_keys/root and copied to
#   /var/jb/var/root/.ssh/authorized_keys every boot.
# - root's password hash is replaced with 13 random crypt characters (an unknown
#   password, like the rootful `pw usermod -h 0 < random`), so no fixed password ever
#   exists; earlier installs that set "alpine" are rehashed once.
LABEL = 'com.refract.ios15.sshd'
STOCK_LABEL = 'com.openssh.sshd'
PLIST = '/var/jb/.refract/sshd.plist'
LISTEN = '127.0.0.1:44'
# 包升级守护（C-09）：openssh-server 升级时 postinst 会 `launchctl load -w` 上游任务，-w 还清掉 disable，
# 22 端口要到下次开机 SETUP 再跑才关。这里加一个 WatchPaths 任务：上游 plist 或 dpkg 状态文件一变
# （dpkg 解包、配置完成都会改写 status），就把上游任务重新 disable + bootout。
# 选 WatchPaths 而不是 dpkg 的 post-invoke 钩子：不改包管理器行为，钩子脚本出错或缺失时也不会让 dpkg 失败。
# 触发时 postinst 可能还没跑（解包先于配置），所以脚本先处理一次，再每 5 秒复查，共 2 分钟。
GUARD_LABEL = 'com.refract.ios15.sshd-guard'
GUARD_PLIST = '/var/jb/.refract/sshd-guard.plist'
GUARD_SCRIPT = '/var/jb/.refract/sshd-guard.sh'
STOCK_PLIST = '/var/jb/Library/LaunchDaemons/' + STOCK_LABEL + '.plist'
DPKG_STATUS = '/var/jb/Library/dpkg/status'
GUARD = '''#!/var/jb/bin/sh
# refract：包安装/升级后把上游 com.openssh.sshd（22 端口、所有网卡、可密码）重新停用（C-09）
PATH=/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH
LAUNCHCTL=/var/jb/usr/libexec/refract-binpack/bin/launchctl
"$LAUNCHCTL" disable system/''' + STOCK_LABEL + ''' 2>/dev/null || true
i=0
while [ "$i" -lt 24 ]; do
    if "$LAUNCHCTL" print system/''' + STOCK_LABEL + ''' >/dev/null 2>&1; then
        "$LAUNCHCTL" disable system/''' + STOCK_LABEL + ''' 2>/dev/null || true
        "$LAUNCHCTL" bootout system/''' + STOCK_LABEL + ''' 2>/dev/null || true
        echo "$(date '+%F %T') refract: 上游 sshd 被包安装重新加载，已再次停用"
    fi
    i=$((i + 1))
    sleep 5
done
exit 0
'''
SETUP = '''#!/var/jb/bin/sh
PATH=/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH
LAUNCHCTL=/var/jb/usr/libexec/refract-binpack/bin/launchctl
mkdir -p /var/jb/var/empty /var/jb/var/run /var/jb/var/log
chmod 0755 /var/jb/var/empty
# OpenSSH 9.7 always uses privilege separation with the compiled-in user "sshd";
# the bootstrap only ships "_sshd", so sshd aborts each connection after KEX until
# a real "sshd" user exists. Create it once (uid 574, group of _sshd).
if ! /var/jb/usr/bin/grep -q '^sshd:' /var/jb/etc/master.passwd; then
    printf 'sshd:*:574:75::0:0:sshd Privilege separation:/var/jb/var/empty:/var/jb/usr/bin/false\\n' >> /var/jb/etc/master.passwd
    /var/jb/usr/sbin/pwd_mkdb -p /var/jb/etc/master.passwd
fi
# Install the dedicated client public key for root key-based login.
mkdir -p /var/jb/var/root/.ssh
cat /var/jb/etc/ssh/refract-authorized_keys/root > /var/jb/var/root/.ssh/authorized_keys
chmod 700 /var/jb/var/root /var/jb/var/root/.ssh
chmod 600 /var/jb/var/root/.ssh/authorized_keys
# Never leave a known root password. pw(8) rejects the bootstrap's own `nobody` entry
# (uid -2), so write a random 13-char crypt string directly (matches no password).
# The marker is new so that installs which earlier set "alpine" are rehashed once.
if [ ! -f /var/jb/.refract/ssh-account-hardened ] || /var/jb/usr/bin/grep -q '^root:/smx7MYTQIi2M:' /var/jb/etc/master.passwd; then
    pwhash=$(LC_ALL=C /var/jb/usr/bin/tr -dc 'A-Za-z0-9./' < /dev/urandom | /var/jb/usr/bin/head -c 13)
    [ "${#pwhash}" -eq 13 ] || pwhash='*'
    /var/jb/usr/bin/sed -i "s|^root:[^:]*:|root:$pwhash:|" /var/jb/etc/master.passwd
    unset pwhash
    /var/jb/usr/sbin/pwd_mkdb -p /var/jb/etc/master.passwd
    : > /var/jb/.refract/ssh-account-hardened
fi
# Host keys (what sshd-keygen-wrapper would do for the stock inetd job).
/var/jb/usr/bin/ssh-keygen -A
# The stock job listens on every interface; keep it off (also undone by an
# openssh-server upgrade's `launchctl load -w`, hence re-applied every boot).
"$LAUNCHCTL" disable system/''' + STOCK_LABEL + ''' 2>/dev/null || true
"$LAUNCHCTL" bootout system/''' + STOCK_LABEL + ''' 2>/dev/null || true
if ! "$LAUNCHCTL" print system/''' + LABEL + ''' >/dev/null 2>&1; then
    "$LAUNCHCTL" bootstrap system ''' + PLIST + '''
fi
# Package upgrades re-enable the stock job mid-session; the guard re-disables it (C-09).
if ! "$LAUNCHCTL" print system/''' + GUARD_LABEL + ''' >/dev/null 2>&1; then
    "$LAUNCHCTL" bootstrap system ''' + GUARD_PLIST + ''' 2>/dev/null || true
fi
'''


def _daemon():
    # -o on the command line wins over sshd_config (first value obtained is used).
    args = ['/var/jb/usr/sbin/sshd', '-D', '-e',
            '-o', 'ListenAddress=' + LISTEN,
            '-o', 'PasswordAuthentication=no',
            '-o', 'KbdInteractiveAuthentication=no',
            '-o', 'PermitRootLogin=prohibit-password',
            '-o', 'AuthenticationMethods=publickey',
            '-o', 'StrictModes=yes']
    return dict(Label=LABEL, ProgramArguments=args, UserName='root', RunAtLoad=True, KeepAlive=True,
                ThrottleInterval=10, StandardOutPath='/var/jb/var/log/refract-sshd.log',
                StandardErrorPath='/var/jb/var/log/refract-sshd.log',
                EnvironmentVariables=dict(PATH='/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin'))


def _guard():
    return dict(Label=GUARD_LABEL, ProgramArguments=['/var/jb/bin/sh', GUARD_SCRIPT], UserName='root',
                WatchPaths=[STOCK_PLIST, DPKG_STATUS], RunAtLoad=False,
                StandardOutPath='/var/jb/var/log/refract-sshd-guard.log',
                StandardErrorPath='/var/jb/var/log/refract-sshd-guard.log')


def material(out, public_key=None):
    if public_key is None:
        directory = out / 'ssh/client'; directory.mkdir(parents=True, exist_ok=True)
        private = directory / 'id_ed25519'
        if not private.exists():
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'refract-ios15-rootless-client',
                            '-f', str(private)], check=True, capture_output=True)
        private.chmod(0o600)
        public_key = private.with_name(private.name + '.pub')
        source = 'dedicated generated local key; private key stays outside payload/TC'
    else:
        public_key = Path(public_key)
        private = None
        source = 'caller-provided public key'
    text = public_key.read_text().strip()
    pieces = text.split()
    if len(pieces) < 2 or pieces[0] not in ('ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256') or '\n' in text:
        raise ValueError('SSH authorized key must be one ordinary public key, not a private key/options script')
    base64.b64decode(pieces[1], validate=True)
    # refract's own loopback sshd job (the stock com.openssh.sshd is disabled by SETUP).
    files = {
        'etc/ssh/refract-authorized_keys/root': ((text + '\n').encode(), 0o600),
        '.refract/setup-ssh.sh': (SETUP.encode(), 0o755),
        PLIST[len('/var/jb/'):]: (plistlib.dumps(_daemon(), fmt=plistlib.FMT_XML), 0o644),
        GUARD_SCRIPT[len('/var/jb/'):]: (GUARD.encode(), 0o755),
        GUARD_PLIST[len('/var/jb/'):]: (plistlib.dumps(_guard(), fmt=plistlib.FMT_XML), 0o644),
    }
    report = dict(schema=2, configured=True, started_on_device=False, listen_address=LISTEN.split(':')[0],
                  port=int(LISTEN.split(':')[1]), authentication='publickey-only', user='root',
                  public_key_source=source, public_key_sha256=a.sha(public_key),
                  private_client_key=str(private) if private else None,
                  host_keys_generated_on_firstboot=True, root_password='random, discarded',
                  stock_daemon_disabled=STOCK_LABEL, launchd_label=LABEL, daemon=_daemon(),
                  stock_daemon_guard=_guard(),
                  host_usage='iproxy 2244 44; ssh -i <private_client_key> -p 2244 root@127.0.0.1',
                  package_files=list(files), separate_firstboot_approval=False)
    a.write_json(out / 'ssh-plan.json', report)
    return files, report
