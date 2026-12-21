"""设备代次：iBEC 里的 NVRAM 标记 refract-id 决定这台设备的本地状态归哪一代。

ECID 只能区分两台设备，区分不了同一台刷过机。刷机会清掉 NVRAM 里的非系统变量，所以：
第一次在 iBEC 里认到设备就写一个随机标记，之后的系统记录、IM4M、donor 快照、LLB 备份、keybags
都放在 state/<设备>/<ECID>/<标记>/ 下（target.GENERATION_ITEMS）。

每次发启动链、iBEC 就绪后调用 ensure()：
- 标记在、且这一代有记录：沿用。
- 标记在、但没有记录（别处写的 / 手动写的）：开新一代。
- 标记不在：刷过机或第一次见到；写新标记开新一代。旧的平铺状态若属于这台设备（升级前装的），
  直接迁进新一代（升级前已刷过机的情况分辨不了，照旧沿用）。
这台 ECID 以前的代、以及它们工作目录里的断点（.checkpoints、boot.json）挪进 state/<设备>/stale/，
不删，误判时能找回。iBSS/iBEC 不需要本机 ticket（gaster pwn 后不验签），所以刷机后第一次也能走到这里。\n读写用 tools/ 自带的 irecovery（见 _Client），不依赖系统库。
"""
import json
import os
import re
import secrets
import shutil
import subprocess
import time

from . import log, target
from .device_identity import parse_irecovery
from .tools import run

VAR = "refract-id"
TOKEN = re.compile(r"^[0-9a-f]{16}$")


class IBootLost(Exception):
    """iBEC 不应答，多半是 iBoot panic（设备会自己回 DFU）：发启动链的一方从头重发。"""


class _Client:
    """用目标清单里的 irecovery（tools/ 自带）读写 iBEC 的 NVRAM。

    -c 只发命令不回显，读值要走交互 shell：它对 getenv 打印返回值。变量不存在时 iBoot 沿用上一次的
    返回，所以同一个 shell 里先读 build-version（iBoot-…）占住，再读标记，只认 16 位十六进制。"""

    def __init__(self, irecovery):
        self.irecovery = irecovery

    def getenv(self, name):
        script = f"getenv build-version\ngetenv {name}\n/exit\n"
        try:
            out = subprocess.run([self.irecovery, "-s"], input=script.encode(), capture_output=True,
                                 timeout=20).stdout.decode(errors="replace")
        except subprocess.TimeoutExpired:
            raise IBootLost("读 iBEC 的 NVRAM 超时")
        values = [line.strip() for line in out.replace("\r", "\n").split("\n") if TOKEN.match(line.strip())]
        return values[-1] if values else None

    def command(self, cmd):
        try:
            run([self.irecovery, "-c", cmd], timeout=20)
        except subprocess.TimeoutExpired:
            raise IBootLost(f"iBEC 不应答：{cmd}")

    def close(self):
        pass


def _record(base):
    path = os.path.join(base, target.GENERATION_FILE)
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_record(base, data):
    path = os.path.join(base, target.GENERATION_FILE)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".tmp", path)


def _legacy_owner(base):
    """平铺布局（分代以前）的状态属于哪台设备；没有平铺状态返回 None，有但没记设备返回 ''。"""
    if not any(os.path.lexists(os.path.join(base, n)) for n in target.GENERATION_ITEMS):
        return None
    try:
        with open(os.path.join(base, "volumes.json")) as f:
            return json.load(f).get("device_id") or ""
    except (OSError, ValueError):
        return ""


def _move_items(src, dst):
    os.makedirs(dst, exist_ok=True)
    for name in target.GENERATION_ITEMS:
        if os.path.lexists(os.path.join(src, name)):
            shutil.move(os.path.join(src, name), os.path.join(dst, name))


def _retire(base, src, label):
    """把一代状态挪进 stale/，连同它记录的系统在工作目录里的断点与启动记录。"""
    from .slots_cli import workdir_of
    dst = os.path.join(base, "stale", f"{label}-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        with open(os.path.join(src, "volumes.json")) as f:
            systems = list(json.load(f).get("systems", {}))
    except (OSError, ValueError):
        systems = []
    _move_items(src, dst)
    for system_id in systems:
        work = workdir_of(system_id)
        for name in (".checkpoints", "boot.json"):
            if os.path.lexists(os.path.join(work, name)):
                os.makedirs(os.path.join(dst, "workdirs", system_id), exist_ok=True)
                shutil.move(os.path.join(work, name), os.path.join(dst, "workdirs", system_id, name))
    if src != base:
        shutil.rmtree(src, ignore_errors=True)
    log.log(f"旧状态已挪到 {os.path.relpath(dst, base)}")


def ensure(ctx, irecovery):
    """iBEC 已就绪（Recovery 模式）时调用。返回 True 表示这次开了新一代（旧状态已作废）。

    本进程在这之前读到的记录（系统、分区、donor…）属于原来那一代：只要当前代次变了（切到别的记录、
    或旧记录被作废），就置 ctx.generation_switched，调用方在 ramdisk 就绪后中止，要求重新运行。"""
    if ctx.dry_run:
        return False
    try:
        out = run([irecovery, "-q"], check=False, timeout=10).stdout or b""
    except subprocess.TimeoutExpired:                    # 设备不在了，irecovery 一直等
        out = b""
    ecid = parse_irecovery(out.decode(errors="replace"))
    if not ecid:
        # iBEC 没应答：多半是它起不来被看门狗复位了（设备回 DFU 或直接重启进系统），交给发链的一方重发/报错
        raise IBootLost("iBEC 里读不到 ECID（设备已离开 Recovery，可能被看门狗复位）")
    base = target.state_dir()
    record = _record(base)
    previous = record.get("current")
    client = _Client(irecovery)
    try:
        token = client.getenv(VAR)
        if token and record.get("current") == [ecid, token]:
            return False
        if token and os.path.isdir(os.path.join(base, ecid, token)):
            log.log(f"设备 {ecid} 代次 {token}：切换到它的记录")
            record["current"] = [ecid, token]
            _save_record(base, record)
            if previous:
                ctx.generation_switched = True
            return False

        fresh = not token
        if fresh:
            token = secrets.token_hex(8)
            client.command(f"setenv {VAR} {token}")
            client.command("saveenv")
            if client.getenv(VAR) != token:
                log.die("iBEC 里写入设备标记失败")
    finally:
        client.close()

    new_dir = os.path.join(base, ecid, token)
    owner = _legacy_owner(base)
    retired = 0
    if fresh and owner in (ecid, ""):
        # 分代以前装的：没法知道升级前有没有刷过机，照旧沿用
        log.log(f"设备 {ecid} 首次分代（标记 {token}），沿用现有记录")
        _move_items(base, new_dir)
    else:
        if owner in (ecid, ""):
            _retire(base, base, f"{ecid}-legacy")
            retired += 1
        for old in sorted(os.listdir(os.path.join(base, ecid))) if os.path.isdir(os.path.join(base, ecid)) else ():
            if old != token and os.path.isdir(os.path.join(base, ecid, old)):
                _retire(base, os.path.join(base, ecid, old), f"{ecid}-{old}")
                retired += 1
        reason = "NVRAM 里没有标记" if fresh else f"标记 {token} 没有本地记录"
        if retired:
            log.log(f"设备 {ecid}：{reason}，判定刷过机，开新一代 {token}；以前的记录作废，需要重新 extract-im4m、快照、安装")
        else:
            log.log(f"设备 {ecid}：第一次见到，开新一代 {token}")
    os.makedirs(new_dir, exist_ok=True)
    record["current"] = [ecid, token]
    _save_record(base, record)
    if retired or (previous and previous != [ecid, token]):
        ctx.generation_switched = True
    return not (fresh and owner in (ecid, ""))
