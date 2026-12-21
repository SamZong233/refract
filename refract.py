#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建与安装入口。--device <设备> 选择设备（devices/ 下只有一台时可省略）。

阶段：
  init          补齐 donor 与 IPSW 派生输入（已有则跳过；all 会自动先跑）
  ramdisk       引导 SSH ramdisk（已在运行时直接沿用）
  extract-im4m  从 LLB 位置重提本机 IM4M，顺带备份原版 LLB（刷机后必做）
  volumes       建 System / Data 卷
  rootfs        清空目标 System 卷并写入系统镜像（需要 root）
  patch-rootfs  写入 overlay 补丁、初始化 Data、设置卷 role
  rootfs-finalize  单独重试安装收尾
  install       volumes + rootfs + patch-rootfs（需要 root）
  build         构建 iBSS / iBEC / DeviceTree / TrustCache / KernelCache
  boot          经 DFU 发送启动链（缺启动包时先 build）
  all           端到端：上面全部（需要 root）
  list          列出当前选择的补丁
  status        读取设备上各卷的版本与 role（需要 ramdisk）

设备上的每个系统有一条记录（编号如 15-1：版本、System/Data 分区、自己的配置、启动包状态）。
volumes 到 boot 的阶段都作用于 --system 指定的系统；--system new:<版本> 新建一个，默认覆盖 s1s2 安装（s1/s2 被占时取最小空号）。
系统的查看、删除、认领、分区识别、donor 快照用 refract.py slots，见 slots --help。
LLB 位置（换成 logo 让设备默认进 DFU / 写回原版）用 refract.py llb status|dfu|restore；
平时保持原版 LLB（睡眠唤醒要靠它），dfu 只在 agent 调试需要重启自动回 DFU 时用；
原机 iOS 12 经 DFU 启动用 refract.py slots boot 12。
ports 里标了 experimental 的目标（从未构建或上机验证过）只能 list / --dry-run，其余阶段要加 --allow-experimental。

示例：
  python3 refract.py slots identify                             # 先识别设备分区
  sudo python3 refract.py all --system new:15                   # 新装一个 iOS 15（默认覆盖 s1s2 安装）
  sudo python3 refract.py all --system new:15 --slices 6/7 --jailbreak-mode rootful
  python3 refract.py boot --system 15-1                         # 启动已装的系统
  python3 refract.py build --system 14-1 --with watch --without camera   # 改配置并记住
"""
import os
import sys

sys.dont_write_bytecode = True                  # 仓库里不留 __pycache__（子进程同样）
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import json

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
import refract_deps

refract_deps.prepend_sys_path()

from core import target
if __name__ == "__main__":
    try:
        target.take_device_arg(sys.argv)      # 设备决定分区布局与状态目录，要先于其余 core 模块定下
    except KeyError as exc:
        sys.exit(f"[ERROR] {exc.args[0]}")
    if not any(a in ("-h", "--help") for a in sys.argv):
        target.require()

from core import log, patch as patchmod
from core.context import Context


from core.flow import Flow


def build_parser():
    p = argparse.ArgumentParser(
        prog="refract.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__)
    p.add_argument("stage", choices=[
        "init", "ramdisk", "extract-im4m", "volumes", "rootfs", "patch-rootfs",
        "rootfs-finalize", "build", "boot", "install", "all", "list", "status"])
    from core.target import devices, names
    p.add_argument("--device", default=None, metavar="DEVICE",
                   help=f"设备（{' / '.join(devices())}），只有一台时可省略；放在任何位置都行，slots/llb 子命令同样适用")
    p.add_argument("--target", default=None,
                   help=f"目标 <设备>-<系统>（{' / '.join(names())}）；用 --system 时随版本，否则取设备的第一个系统")
    p.add_argument("--features", default=None,
                   help="逗号分隔，整体替换清单的 features")
    p.add_argument("--with", dest="with_features", default=None, metavar="FEATURES",
                   help="逗号分隔，在清单（或 --features）基础上追加功能")
    p.add_argument("--without", dest="without_features", default=None, metavar="FEATURES",
                   help="逗号分隔，从清单（或 --features）里去掉功能")
    p.add_argument("--patches", default=None,
                   help="逗号分隔的 KC patch ID，覆盖 KC 功能选择；空串选择基础 KC")
    p.add_argument("--exclude", default=None,
                   help="逗号分隔的 patch ID，排除指定补丁")
    p.add_argument("--bootargs", default=None, help="覆盖 boot-args")
    p.add_argument("--data-protection", choices=["none", "encrypted"], default=None,
                   help="Data 保护模式（默认使用目标配置）")
    p.add_argument("--jailbreak-mode", choices=["rootless", "rootful"], default=None,
                   help="iOS15+ palera1n 布局，默认 rootless；rootful 后端未实现的目标拒绝实跑")
    p.add_argument("--n66-ipsw", default=None, help="目标版本的 iPhone 6s Plus IPSW")
    p.add_argument("--j96-ipsw", default=None, help="目标版本的 iPad mini 4 IPSW")
    p.add_argument("--system", default=None, metavar="ID",
                   help="系统编号（如 15-1，slots list 查看）或 new:<版本>（新建，默认覆盖 s1s2 安装）。"
                        "卷号、卷名、配置取自系统记录，目标随版本，工作目录 build/systems/<编号>；"
                        "同时给出的 --features/--with/--without/--jailbreak-mode/--data-protection/--bootargs 会记入该系统"
                        "（--dry-run 或另指 --workdir 时只在本次生效）")
    p.add_argument("--slices", default=None, metavar="SYS/DATA",
                   help="配合 --system new:<版本> 指定分区号，如 4/5；1/2 = 覆盖 s1s2 安装（占原机 System/Data，原机系统作废，需要 donor 快照）")
    p.add_argument("--name", default=None,
                   help="配合 --system new:<版本> 指定系统名称（System 卷名，Data 卷为「名称 - Data」），"
                        "缺省如 iOS 15、macOS 12；已有系统改名用 slots rename")
    p.add_argument("--workdir", default=None, help="产物工作目录")
    p.add_argument("--keep-data", action="store_true",
                   help="实验性：安装时不重建 Data 卷（未在设备上验证）")
    p.add_argument("--recreate-data-b", action="store_true",
                   help="iOS 13 的 s5/DataB 清理失败时，允许清空并重建该卷")
    p.add_argument("--llb", choices=("dfu", "restore"), default=None,
                   help="all：装完、启动前设置开机方式：dfu=开机默认进 DFU（仅 agent 调试用，唤醒会掉 DFU），restore=写回原版 LLB（正常开机进 iOS 12）")
    p.add_argument("--allow-manual", action="store_true", help="执行 manual 的 patch")
    p.add_argument("--allow-experimental", action="store_true",
                   help="允许构建、安装 ports 里标为 experimental 的目标（从未构建或上机验证过）")
    p.add_argument("--dry-run", action="store_true", help="只演练，不碰设备/不产出")
    p.add_argument("--no-identity-check", action="store_true", help="boot 时不校验设备身份")
    p.add_argument("--safe-mode", action="store_true",
                   help="越狱安全模式：本次开机不跑 rc.d、不加载越狱 LaunchDaemons（boot-args 加 refract_safe=1，不记入系统）")
    return p


# 作用于某个系统的阶段（必须 --system）
SYSTEM_STAGES = {"volumes", "rootfs", "patch-rootfs", "rootfs-finalize", "install", "all", "build", "boot"}
# 会读取设备端来源（SystemA）或清空分区的阶段；只有这些阶段需要 donor 门禁。
SLOT_DEVICE_STAGES = {"volumes", "rootfs", "patch-rootfs", "rootfs-finalize", "install", "all"}


def _split(text):
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def resolve_system(args):
    """--system：取出（或准备新建）系统记录，合上命令行给的配置。

    返回 (编号, 记录, 状态, commit)。记录里的配置已是合并后的；commit() 才真正写入（新建或改配置），
    由 make_flow 在补丁选择通过之后调用，命令行给错 feature 时不会把错配置记进去。"""
    from core import slots
    from core.slots_cli import state_path
    spec = args.system
    state = slots.load_state(state_path())
    if spec.startswith("new:"):
        version = spec[4:]
        if version not in slots.VERSION_TARGETS:
            log.die(f"版本 {version} 不可安装（可选 {', '.join(slots.VERSION_TARGETS)}）")
        if args.dry_run:
            log.die("演练不新建系统：先去掉 --dry-run 建好，或指定已有编号")
        if args.slices:
            try:
                system, data = (int(x.lstrip("s")) for x in args.slices.split("/"))
            except ValueError:
                log.die("--slices 格式应为 4/5")
        else:
            try:
                system, data = slots.default_slices(state, version)
            except slots.SlotError as exc:
                log.die(str(exc))
            if slots.is_overwrite_pair(system, data):
                log.log("默认覆盖 s1s2 安装（System s1 + Data s2，原机系统作废）；要装到空闲分区用 --slices")
        config = slots.default_config(version)
    else:
        if spec not in state["systems"]:
            log.die(f"没有系统 {spec}（refract.py slots list 查看）")
        if args.slices:
            log.die("--slices 只用于 new:<版本>；已有系统的分区在 slots 里改")
        if args.name:
            log.die("--name 只用于 new:<版本>；已有系统改名用 refract.py slots rename <编号> <名称>")
        config = dict(state["systems"][spec]["config"])
        version = state["systems"][spec]["version"]
    features = config["features"]
    if args.features is not None:
        features = _split(args.features)
    if args.with_features:
        features = list(dict.fromkeys(features + _split(args.with_features)))
    if args.without_features:
        drop = set(_split(args.without_features))
        features = [f for f in features if f not in drop]
    config["features"] = features
    if args.jailbreak_mode:
        config["jailbreak_mode"] = args.jailbreak_mode
    if args.data_protection:
        config["data_protection"] = args.data_protection
    if args.bootargs is not None:
        config["bootargs"] = args.bootargs
    try:
        if spec.startswith("new:"):
            preview, sid = slots.new_system(state, version, system, data, config, name=args.name)

            def commit():
                holder = {}

                def create(st):
                    new, holder["id"] = slots.new_system(st, version, system, data, config, name=args.name)
                    return new
                slots.mutate(state_path(), create)
                if holder["id"] != sid:
                    log.die(f"编号 {sid} 已被占用，请重试")
                log.log(f"新建系统 {sid}「{preview['systems'][sid]['names']['system']}」：System s{system} · Data s{data}")
        else:
            sid = spec
            changed = config != state["systems"][sid]["config"]
            preview = slots.set_config(state, sid, config) if changed else state

            def commit():
                # 演练、或另指 --workdir 的试验性构建只在本次生效，不改系统记录
                if changed and not args.dry_run and args.workdir is None:
                    slots.mutate(state_path(), lambda st: slots.set_config(st, sid, config))
                    log.log(f"{sid} 的配置已更新")
    except slots.SlotError as exc:
        log.die(str(exc))
    return sid, preview["systems"][sid], preview, commit


def system_binding(sid, record, state, stage):
    """权限与 donor 门禁。返回 donor 快照目录或 None。build、boot 不碰分区，不做门禁。

    写盘阶段：目标为 s1，或者 s1 已不是原机系统时，必须有可用快照；否则设备端来源会读到错误的分区。
    没有快照、但 s1 上还是原机系统（或还没识别过）时不拦：进 ramdisk 后自动从 s1 抓（flow._need_ramdisk）。
    返回 (donor 快照目录或 None, 是否要自动抓)。
    """
    from core import slots
    from core.slots_cli import donor_ready, _donor_dir
    ready = donor_ready(state)
    auto = False
    if stage in SLOT_DEVICE_STAGES:
        s1 = str(slots.ORIGINAL_SLICES[0])
        native = state.get("content", {}).get(s1, slots.purpose(slots.NATIVE, "Sys")) == slots.purpose(slots.NATIVE, "Sys")
        if not ready:
            if not native:
                log.die("需要 donor 快照：s1 上已不是原机系统，设备端来源只能从快照读取，而快照没有了（刷机后重新抓）")
            auto = True
        for index in (record["system"], record["data"]):
            try:
                slots.check_format(state, index, ready or auto)
            except slots.SlotError as exc:
                log.die(str(exc))
    return (_donor_dir(state) if ready else None), auto


def make_flow(args):
    from core import slots
    workdir = args.workdir
    sid = record = commit = None
    if args.system:
        sid, record, state, commit = resolve_system(args)
        expected = slots.VERSION_TARGETS[record["version"]]
        if args.target and args.target != expected:
            log.die(f"系统 {sid} 是 iOS {record['version']}，对应目标 {expected}，不是 {args.target}")
        args.target = expected
        if workdir is None:
            workdir = os.path.join(REPO, "build", "systems", sid)
    elif args.stage in SYSTEM_STAGES:
        log.die(f"{args.stage} 作用于某个系统：用 --system 指定编号（slots list 查看），或 --system new:<版本> 新建")
    if args.target is None:
        args.target = next(iter(slots.VERSION_TARGETS.values()))
    ctx = Context(args.target, workdir=workdir, dry_run=args.dry_run)
    # 实验性目标：没有 --allow-experimental 时只许 list / --dry-run；要在新建系统记录（commit）之前拦下
    try:
        notice = target.experimental_gate(ctx.t, allow=args.allow_experimental,
                                          readonly=args.stage == "list" or args.dry_run)
    except target.ExperimentalTarget as exc:
        log.die(str(exc))
    if notice:
        log.warn(notice)
    ctx.allow_data_b_recreate = getattr(args, "recreate_data_b", False) and not getattr(args, "keep_data", False)
    if record:
        config = record["config"]
        ctx.slot = {"id": sid, "version": record["version"], "system": record["system"],
                    "data": record["data"], "names": dict(record["names"])}
        ctx.donor_dir, ctx.donor_auto = system_binding(sid, record, state, args.stage)
        ctx.keep_data = bool(getattr(args, "keep_data", False))
        ctx.llb_mode = getattr(args, "llb", None)
        ctx.t["features"] = list(config["features"])
        overrides = target.apply_settings(ctx.t, config.get("settings"))
        if overrides:
            log.log("系统记录里的开关覆盖（slots set --setting）："
                    + "，".join(f"{k}={v}" for k, v in sorted(overrides.items())))
        if record.get("settings_pending_rootfs") and args.stage in ("build", "boot"):
            log.warn(f"{sid} 的开关改过，但还没重跑 patch-rootfs：设备上的文件还是旧开关的，启动包却按新开关构建"
                     f"（TrustCache 可能不收设备上还在的程序）。先 patch-rootfs --system {sid}，再 build / boot")
        args.jailbreak_mode = config.get("jailbreak_mode")
        args.data_protection = config["data_protection"]
        args.bootargs = config.get("bootargs") or None
        args.features = args.with_features = args.without_features = None
    if args.bootargs:
        # 自定义值整体替换清单默认值；清单 bootargs_required 里的必需项缺了就补上
        try:
            ctx.t["bootargs"], added, overridden, dropped = target.merge_bootargs(
                args.bootargs, ctx.t.get("bootargs_required", ()))
        except target.BootArgsError as exc:
            log.die(str(exc))
        if dropped:
            log.warn(f"自定义 boot-args 里有重复的键，只保留最后一次，已去掉：{' '.join(dropped)}")
        if added:
            log.log(f"自定义 boot-args 缺必需项，已补上：{' '.join(added)}")
        for want, have in overridden:
            log.warn(f"自定义 boot-args 用 {have} 覆盖了必需项 {want}，按用户的值启动")
    if args.safe_mode:
        ctx.t["bootargs"] += " refract_safe=1"
    if args.data_protection:
        if args.data_protection not in ctx.t.get("data_protection_modes", ("none", "encrypted")):
            log.die(f"{ctx.t['name']} 使用 encrypted Data")
        ctx.t["data_protection"] = args.data_protection
    if args.n66_ipsw:
        ctx.set_ipsw_input("n66", args.n66_ipsw)
    if args.j96_ipsw:
        ctx.set_ipsw_input("j96", args.j96_ipsw)
    if args.features is not None:
        ctx.t["features"] = _split(args.features)
    if args.with_features:
        ctx.t["features"] = list(dict.fromkeys(ctx.t.get("features", []) + _split(args.with_features)))
    if args.without_features:
        drop = set(_split(args.without_features))
        ctx.t["features"] = [f for f in ctx.t.get("features", []) if f not in drop]
    if args.patches is not None:
        ctx.t["kc_patches"] = [x.strip() for x in args.patches.split(",") if x.strip()]
    if args.exclude is not None:
        ctx.t["exclude"] = list(dict.fromkeys(ctx.t.get("exclude", []) +
                                    [x.strip() for x in args.exclude.split(",") if x.strip()]))
    from core.jailbreak_mode import configure, require_backend
    try:
        requested_mode = getattr(args, "jailbreak_mode", None)
        if requested_mode == "rootless" and "rootless" in (args.without_features or "").split(","):
            raise ValueError("--without rootless conflicts with --jailbreak-mode rootless")
        configure(ctx.t, requested_mode)
        require_backend(ctx.t, args.stage, dry_run=args.dry_run)
    except ValueError as exc:
        log.die(str(exc))
    selection = patchmod.select(ctx.t)
    try:
        require_backend(ctx.t, args.stage, dry_run=args.dry_run,
                        palera1n_active=any(p.id == "kc.palera1n" for p in selection["kc"]))
    except ValueError as exc:
        log.die(str(exc))
    if commit:
        commit()
    flow = Flow(ctx, selection, allow_manual=args.allow_manual,
                identity_check=not args.no_identity_check)
    return ctx, selection, flow


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "llb":
        from core.llb import main as llb_main
        return llb_main(argv[1:])
    if argv and argv[0] == "slots":
        from core.slots_cli import main as slots_main
        return slots_main(argv[1:])
    args = build_parser().parse_args(argv)
    ctx, selection, flow = make_flow(args)

    if args.stage == "list":
        log.log(f"目标 {ctx.t['name']}  features={ctx.t.get('features')}")
        from core.jailbreak_mode import palera1n_enabled, selected_mode
        if palera1n_enabled(ctx.t) and selected_mode(ctx.t):
            log.log(f"palera1n jailbreak mode={selected_mode(ctx.t)}")
        print(patchmod.summary(selection))
        return 0

    dispatch = {
        "init": flow.init,
        "ramdisk": flow.ramdisk,
        "extract-im4m": flow.extract_im4m,
        "volumes": flow.volumes,
        "rootfs": flow.rootfs,
        "patch-rootfs": flow.patch_rootfs,
        "rootfs-finalize": flow.rootfs_finalize,
        "build": flow.build,
        "boot": flow.boot,
        "install": flow.install,
        "all": flow.all,
        "status": flow.status,
    }
    try:
        dispatch[args.stage]()
    except BaseException:
        # 代次切换后的记录属于另一代，不能往里记
        if ctx.slot and not args.dry_run and args.stage == "all" and not getattr(ctx, "generation_switched", False):
            _record_partial_all(ctx, getattr(flow, "done_stages", ()))
        raise
    finally:
        flow.close()
    if ctx.slot and not args.dry_run:
        record_stage(ctx, args.stage)
    return 0


def _record_partial_all(ctx, done):
    """all 中途失败（多为最后的启动）：已经完成的安装、构建照样记账，不因启动失败把系统记成未装。"""
    try:
        for stage in ("install", "build"):
            if stage in done:
                record_stage(ctx, stage)
    except Exception as exc:
        log.warn(f"记录已完成的阶段失败：{exc}")


def record_stage(ctx, stage):
    """阶段完成后记账：补丁写完即已装；启动包按 boot.json 记下输入哈希。"""
    from core import slots
    from core.slots_cli import state_path, boot_sha
    from core.flow import rootfs_complete
    sid = ctx.slot["id"]
    if stage in ("patch-rootfs", "install", "all"):
        # rootfs 必须完整写完过（完成标记）才记已装；已记为已装的（早于标记功能装的）只补跑补丁时保持
        if rootfs_complete(ctx) or slots.load_state(state_path())["systems"][sid]["installed"]:
            slots.mutate(state_path(), lambda st: slots.clear_settings_pending(slots.record_installed(st, sid), sid))
            log.log(f"{sid} 已记为已装")
        else:
            log.warn(f"{sid} 的 rootfs 没有完整写完（缺完成标记）：不记为已装，先重跑 rootfs 或 install")
    boot_json = ctx.wk("boot.json")
    if stage in ("build", "boot", "all") and os.path.isfile(boot_json):
        with open(boot_json, encoding="utf-8") as stream:
            sha = boot_sha(json.load(stream))
        slots.mutate(state_path(), lambda st: slots.record_boot(st, sid, sha))


def _terminate_as_interrupt(signum, frame):
    # GUI 的「取消」发 SIGTERM。默认处理会直接退出、不跑 finally，留下占端口的 iproxy；
    # 按 Ctrl-C 处理，让 flow.close() 照常收尾。并行 worker 被进程池结束时直接退出，不刷 traceback。
    if os.getpid() != _MAIN_PID:
        os._exit(1)
    raise KeyboardInterrupt


_MAIN_PID = os.getpid()


def _return_ownership(repo):
    """经 sudo 运行时，生成的文件（构建产物、__pycache__、工具编译结果…）归 root，之后不经 sudo 的阶段就写不进去。
    退出前把整个仓库里的文件属主还给调用 sudo 的用户（不进入挂载点）。"""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if os.geteuid() != 0 or not uid or not gid:
        return
    uid, gid = int(uid), int(gid)
    for current, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if not os.path.ismount(os.path.join(current, d))]
        for name in [*dirs, *files, None]:
            path = current if name is None else os.path.join(current, name)
            try:
                if os.lstat(path).st_uid != uid:
                    os.lchown(path, uid, gid)
            except OSError:
                pass


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, _terminate_as_interrupt)
    import atexit
    atexit.register(_return_ownership, os.path.dirname(os.path.abspath(__file__)))
    try:
        sys.exit(main())
    except log.Die as e:
        sys.exit(e.code if isinstance(e.code, int) else 1)
    except KeyboardInterrupt:
        sys.exit(130)
