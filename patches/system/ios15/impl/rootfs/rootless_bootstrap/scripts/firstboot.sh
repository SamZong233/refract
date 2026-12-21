#!/var/jb/bin/sh
set -u
PATH=/var/jb/usr/bin:/var/jb/bin:/var/jb/usr/sbin:/var/jb/sbin:/usr/bin:/bin:/usr/sbin:/sbin
export PATH HOME=/var/jb/var/root TMPDIR=/var/tmp
BASE=/.refract-bootstrap/rootless
IFS= read -r PACKAGE_ID < "$BASE/package.identity"
STATE=/var/jb/.refract
mkdir -p "$STATE"
# tweak 注入运行时（ellekit）：refract 把它放在 System 的 /usr/lib/refract-tweaks 暂存区，
# Data 挂上后（即此刻）拷到 /var/jb（systemhook 与 tweak 依赖在这里找 libellekit/CydiaSubstrate）。只做一次。
if [ -d /usr/lib/refract-tweaks ] && [ ! -f "$STATE/ellekit-staged" ]; then
    cp -a /usr/lib/refract-tweaks/. /var/jb/ 2>/dev/null && : > "$STATE/ellekit-staged" \
        || echo 'refract rootless: ellekit stage failed (continuing)'
fi
# stage0 creates the Data preboot path with plain `mkdir -p`; OpenPAM refuses modules
# under any non-root-owned or group/other-writable ancestor, which kills sshd/sudo auth.
IFS= read -r DIR < "$BASE/expected-root"
while [ "$DIR" != /private/var ]; do
    chown 0:0 "$DIR"; chmod go-w "$DIR"
    DIR=${DIR%/*}
done
if [ ! -f "$STATE/configured" ]; then
    echo 'refract rootless: firstboot dpkg'
    export NO_PASSWORD_PROMPT=1
    /var/jb/bin/sh "$STATE/prep-bootstrap-deferred-ssh.sh" || echo 'refract rootless: prep-bootstrap failed (continuing)'
    /var/jb/usr/bin/dpkg -i "$STATE"/offline-debs/*.deb || echo 'refract rootless: dpkg -i failed (continuing)'
    /var/jb/usr/bin/dpkg --configure -a || echo 'refract rootless: dpkg --configure failed (continuing)'
    # Register Sileo with LaunchServices once, at install time only. Sileo.app and its
    # registration persist on Data across tethered boots; re-running uicache every boot
    # re-registers mid-launch and makes Sileo crash until it settles.
    count=0
    while [ "$count" -lt 5 ]; do
        /var/jb/usr/bin/uicache -p /var/jb/Applications/Sileo.app && break
        count=$((count + 1))
        sleep 3
    done
    printf '%s\n' "$PACKAGE_ID" > "$STATE/configured"
fi
/var/jb/usr/libexec/refract-rootless-runtime start --binding "$BASE/binding.json" --package "$BASE/package.identity" \
    || echo 'refract rootless: runtime start failed (continuing)'
/var/jb/bin/sh "$STATE/setup-ssh.sh" || echo 'refract rootless: ssh setup failed (continuing)'
# 越狱开机：跑 rc.d、加载越狱 LaunchDaemons（palera1n 由 launchd hook 在开机早期做，这里由开机脚本补做）；
# refract.py boot --safe-mode（boot-args 带 refract_safe=1）时都跳过，sshd 照常（palera1n 安全模式也保留 sshd）
case " $(sysctl -n kern.bootargs 2>/dev/null) " in
*" refract_safe=1 "*)
    echo 'refract rootless: safe mode, skipping rc.d and LaunchDaemons' ;;
*)
    for script in /var/jb/etc/rc.d/*; do
        if [ -x "$script" ]; then "$script" || echo "refract rootless: $script failed"; fi
    done
    /var/jb/usr/libexec/refract-binpack/bin/launchctl bootstrap system /var/jb/Library/LaunchDaemons || true
    # 上面整目录加载会把上游 com.openssh.sshd（22 端口、所有网卡、可密码登录）也拉起来；
    # SSH 只走 refract 自己的 127.0.0.1:44 仅密钥任务（setup-ssh.sh），这里再卸掉一次
    /var/jb/usr/libexec/refract-binpack/bin/launchctl bootout system/com.openssh.sshd 2>/dev/null || true ;;
esac

echo 'refract rootless: firstboot done'
