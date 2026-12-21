"""系统与分区命令：refract.py slots [--target 目标] <动作>。网页“系统与分区”调用的也是这里的动作。

--target 决定设备操作（识别、删除、快照…）用哪个目标的 ramdisk；安装、启动、重建按系统的版本自动选目标。

动作：
  list                       列出系统、分区与设备状态
  new <版本> [--slices 4/5]   新建系统记录（不碰设备；分区默认覆盖 s1s2 安装），配置取目标默认值
  set <编号> [--slices 4/5] [--features …] [--jailbreak-mode …] [--data-protection …] [--bootargs …]
                             改系统的分区（仅未装时）或配置
  identify                   在设备上识别分区（System 看版本、Data 看系统标记），核对系统记录（需要 ramdisk）
  install <编号> [--keep-data] 安装（建卷、写系统、补丁）并构建启动包
  rebuild <编号>              重建启动包
  boot <编号|12>              启动该系统（启动包与配置不符时先重建）；12 为原机 iOS 12
  （install / rebuild / boot 遇到实验性目标要加 --allow-experimental，透传给 refract.py 各阶段）
  delete <编号>               删除系统：删掉它的两个卷（s1 只清空）并删除记录与工作目录（需要 ramdisk）
  adopt <版本> <sN> <sM>      认领设备上已装好、没有记录的系统（检查 System 版本，给 Data 写系统标记）
  format <sN>                清空分区内容（受权限与 donor 门禁约束）
  snapshot / verify          生成 / 检查 donor 快照
  rebind-device              把记录改绑到当前连接设备的 ECID
"""
import argparse
import json
import os
import shutil
import sys

from . import device_identity, donors, slots, target

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
def state_path():
    """这一代的分区与系统记录（随 iBEC 里的设备标记分代，见 core/generation.py）。"""
    return os.environ.get("REFRACT_SLOTS_STATE") or os.path.join(target.generation_dir(), "volumes.json")


def donor_root():
    return os.environ.get("REFRACT_DONOR_ROOT") or os.path.join(target.generation_dir(), "donors")
DEVICE_WORK = os.path.join(REPO, "build", "slots")
TARGET = next(iter(slots.VERSION_TARGETS.values()))   # 设备操作（识别、删除、快照…）用的目标；slots --target 可改
ALLOW_EXPERIMENTAL = False   # slots --allow-experimental：install / rebuild / boot 调 refract.py 各阶段时透传
SOURCE_BUILD = target.device(target.current())["native"]["build"]   # 原机 SystemA 的 build


def workdir_of(system_id):
    return os.path.join(REPO, "build", "systems", system_id)


def _state():
    return slots.load_state(state_path())


def _update(fn):
    """所有写入都经过这里：加锁、读取、修改、保存（CLI 与网页不会互相覆盖）。"""
    return slots.mutate(state_path(), fn)


def _donor_dir(state):
    device_id = state.get("device_id")
    if not device_id:
        return None
    return os.path.join(donor_root(), device_id)


def donor_ready(state):
    path = _donor_dir(state)
    return bool(path) and os.path.isdir(path) and not donors.verify(path)


def _parse_slice(text):
    if not text.startswith("s") or not text[1:].isdigit():
        raise slots.SlotError(f"分区号格式应为 sN: {text}")
    return int(text[1:])


def parse_pair(text):
    try:
        system, data = (int(x.strip().lstrip("s")) for x in text.split("/"))
    except ValueError:
        raise slots.SlotError(f"分区格式应为 4/5: {text}")
    return system, data


def bind_identity(rd, rebind=False):
    """读取设备 ECID 并与记录对齐。首次读到时写入；不一致则拒绝（除非 rebind）。返回 ECID。"""
    ecid = rd.device_ecid or rd.read_ecid_ramdisk()
    if not ecid:
        raise slots.SlotError("无法读取设备 ECID：请确认设备已进入 DFU 并能启动 ramdisk")
    def apply(state):
        if rebind:
            return {**state, "device_id": ecid}
        try:
            new, _ = device_identity.bind(state, ecid)
        except device_identity.IdentityError as exc:
            raise slots.SlotError(str(exc))
        return new
    _update(apply)
    return ecid


def _device_flow(workdir="device", rebind=False):
    """建立 ramdisk 会话并绑定设备身份。返回 (ctx, flow)。"""
    from core.context import Context
    from core.flow import Flow
    from core import patch as patchmod
    ctx = Context(TARGET, workdir=os.path.join(DEVICE_WORK, workdir))
    flow = Flow(ctx, patchmod.select(ctx.t), identity_check=False)
    try:
        flow.ramdisk()
        bind_identity(flow.rd, rebind=rebind)
        # 设备会话也可能要加载 SEP（识别加密卷等）：s1 已清空时固件只能从 donor 快照取
        state = _state()
        if donor_ready(state):
            ctx.donor_dir = _donor_dir(state)
    except BaseException:
        flow.close()
        raise
    return ctx, flow


def _patcher(argv):
    """在本进程里跑 refract.py 的一个阶段。给了 slots --allow-experimental 时一并带上（实验性目标的门禁在各阶段里）。"""
    import refract
    from core.log import Die
    argv = list(argv)
    if ALLOW_EXPERIMENTAL and "--allow-experimental" not in argv:
        argv.append("--allow-experimental")
    try:
        return refract.main(argv) or 0
    except Die as exc:
        raise slots.SlotError(str(exc))


def boot_sha(boot):
    """启动包输入哈希：只由 bootargs、分区绑定、补丁选择与 Data 保护模式决定（取自 boot.json）。"""
    return slots.boot_inputs_sha({"bootargs": boot.get("bootargs"), "mounts": boot.get("mounts"),
                                  "selection": boot.get("selection"),
                                  "data_protection": boot.get("data_protection")})


# ---------------------------------------------------------------- 只读与记录

def describe(sid, record):
    config = record["config"]
    mode = config.get("jailbreak_mode")
    boot = record.get("boot")
    status = record.get("install_status", "unverified" if record["installed"] else "planned")
    state = {"installed": "已装", "planned": "未装", "unverified": "待识别"}[status]
    if record.get("adopted"):
        state += "（认领）"
    boot_text = "未构建" if not boot else ("过期" if boot.get("stale") else "已构建")
    return (f"{sid:<9} {record['names']['system']}  s{record['system']}/s{record['data']}  {state}  "
            f"Data {config['data_protection']}{'  ' + mode if mode else ''}  启动包 {boot_text}")


def cmd_list(args):
    state = _state()
    identified = slots.current_identification(state)
    by_index = None if identified is None else {int(k): v for k, v in identified.items()}
    systems = {}
    for sid, record in state["systems"].items():
        status, _, _ = slots.installation_status(state, sid, by_index)
        systems[sid] = {**record, "installed": status == "installed", "install_status": status}
    slices = slots.slice_table(state, identified)
    if args.json:
        print(json.dumps({"systems": systems, "slices": slices,
                          "device_id": state.get("device_id"), "donor_ready": donor_ready(state)},
                         ensure_ascii=False, indent=2))
        return 0
    print(f"设备（ECID，自动读取）: {state.get('device_id') or '未绑定（连接设备后会自动绑定）'}")
    print(f"donor 快照: {'可用' if donor_ready(state) else '不可用'}")
    print("系统:" if systems else "系统: 无")
    for sid in sorted(systems, key=lambda x: [(0, int(n), "") if n.isdigit() else (1, 0, n) for n in x.split("-")]):
        print("  " + describe(sid, systems[sid]))
    print("分区:")
    for row in slices:
        print(f"  s{row['slice']:<3} {row['belongs'] or '—':<12} 内容 {row['content'] or '（空）'}")
    return 0


def _config_from(args, base):
    config = dict(base)
    if args.features is not None:
        config["features"] = [f.strip() for f in args.features.split(",") if f.strip()]
    if args.jailbreak_mode:
        config["jailbreak_mode"] = args.jailbreak_mode
    if args.data_protection:
        config["data_protection"] = args.data_protection
    if args.bootargs is not None:
        # 先查引号与长度，免得存下一个每个阶段都会被拒的值（必需项合并后的总长在各阶段开始时再查）
        try:
            target.split_bootargs(args.bootargs)
            target.check_bootargs_length(args.bootargs, reserve=target.BOOTARGS_RESERVE, what="自定义 boot-args")
        except target.BootArgsError as exc:
            raise slots.SlotError(str(exc))
        config["bootargs"] = args.bootargs
    return config


def cmd_new(args):
    holder = {}

    def apply(state):
        if args.slices:
            system, data = parse_pair(args.slices)
        else:
            system, data = slots.default_slices(state, args.version)
        config = _config_from(args, slots.default_config(args.version))
        new, holder["id"] = slots.new_system(state, args.version, system, data, config, name=args.name)
        return new
    state = _update(apply)
    print("新建 " + describe(holder["id"], state["systems"][holder["id"]]))
    return 0


def cmd_rename(args):
    """改系统名称。设备上已有它的卷（装过，或最近一次识别里有）时进 ramdisk 一起改卷名。"""
    from . import slots_device
    state = _state()
    record = slots.get_system(state, args.id)
    new_state = slots.set_name(state, args.id, args.name)
    names = new_state["systems"][args.id]["names"]
    if slots.may_be_on_device(state, args.id):
        ctx, flow = _device_flow("device")
        try:
            for index in slots_device.rename_volumes(ctx, record, names):
                print(f"s{index} 已改名")
        finally:
            flow.close()
    _update(lambda s: slots.set_name(s, args.id, args.name))
    print(f"{args.id} 改名为「{names['system']}」（Data 卷「{names['data']}」）")
    return 0


def cmd_set(args):
    def apply(state):
        record = slots.get_system(state, args.id)
        if args.slices:
            state = slots.set_slices(state, args.id, *parse_pair(args.slices))
        return slots.set_config(state, args.id, _config_from(args, record["config"]))
    state = _update(apply)
    print(describe(args.id, state["systems"][args.id]))
    return 0


def cmd_verify(args):
    state = _state()
    path = _donor_dir(state)
    if not path or not os.path.isdir(path):
        print("donor 快照不存在")
        return 1
    problems = donors.verify(path)
    if problems:
        print("\n".join(problems))
        return 1
    print("donor 快照完整")
    return 0


def cmd_rebind_device(args):
    """显式改绑到当前连接的设备。原设备的 donor 快照目录保留，不会被覆盖。"""
    ctx, flow = _device_flow("device", rebind=True)
    try:
        print(f"记录已改绑到设备 {_state()['device_id']}")
    finally:
        flow.close()
    return 0


# ---------------------------------------------------------------- 设备操作

def cmd_snapshot(args):
    from . import slots_device
    ctx, flow = _device_flow("snapshot")
    try:
        device_id = _state()["device_id"]
        dest = os.path.join(donor_root(), device_id)
        manifest = slots_device.snapshot_device(ctx, flow.rd, dest, device_id, SOURCE_BUILD)
        print(f"快照完成：{len(manifest['files'])} 个文件 → {dest}")
    finally:
        flow.close()
    return 0


def _encrypted(state, slice_no):
    owner = slots.slice_owners(state).get(slice_no)
    if owner and owner[1] == "Data":
        return state["systems"][owner[0]]["config"]["data_protection"] == "encrypted"
    return False


def cmd_format(args):
    from . import slots_device
    state = _state()
    slice_no = _parse_slice(args.slice)
    slots.check_format(state, slice_no, donor_ready(state))
    ctx, flow = _device_flow("format")
    try:
        left = slots_device.wipe_slice(ctx, flow.rd, slice_no, encrypted=_encrypted(state, slice_no),
                                       on_deleted=lambda: _update(lambda s: slots.mark_formatted(s, slice_no)))
    finally:
        flow.close()
    _update(lambda s: slots.mark_formatted(s, slice_no))
    print(f"s{slice_no} 已清空（剩余 {left} 项）；用到它的系统已记为未装")
    return 0


def cmd_identify(args):
    """统一识别（deep）：全部卷，加密的 Data 也尝试用 -o protect 挂载。结果写入记录，并核对系统记录。"""
    from core.volume_identify import identify_all
    ctx, flow = _device_flow("device")
    try:
        usb = device_identity.usb_connection()
        results = identify_all(ctx, flow.rd, deep=True)
        if usb != device_identity.usb_connection():
            usb = []
    finally:
        flow.close()
    found = {str(k): v.to_dict() for k, v in results.items()}
    state = _update(lambda s: slots.record_identification(s, found, usb))
    for sid in sorted(state["systems"]):
        if state["systems"][sid]["installed"]:
            status, note = slots.pair_status(state, sid, {k: v.to_dict() for k, v in results.items()})
            print(f"[{status}] {note}")
    print("分区识别结果:")
    for index in sorted(results):
        info = results[index]
        print(f"  s{index}: {info.name or '?'} kind={info.kind or '未知'} build={info.build} version={info.version} "
              f"marker={info.marker} encrypted={info.encrypted} | {info.note}")
    return 0


def cmd_delete(args):
    """删除系统：它的卷在设备上删掉（s1 原机分区只清空），然后删记录与工作目录。
    没装过、设备上也没有它的卷（按最近一次识别）时只删记录。"""
    from . import slots_device
    from .slots_device import volume_name
    from .apfs import Apfs
    state = _state()
    record = slots.get_system(state, args.id)
    # 原机 s1/s2 只有记录内容已不是原机内容时才动（没装过的系统不会清空原机 Data）
    candidates = slots.slices_on_device(state, args.id)
    if candidates:
        ctx, flow = _device_flow("device")
        try:
            present = {v[0]: v for v in Apfs(ctx).volumes()}
            plan = [(index, kind) for index, kind in ((record["data"], "data"), (record["system"], "system"))
                    if index in present and index in candidates]
            # 先把所有分区的检查做完，任何一个不通过都不清空/删除任何分区
            current = _state()
            ready = donor_ready(current)
            for index, kind in plan:
                if index in slots.ORIGINAL_SLICES:
                    slots.check_format(current, index, ready)
                    continue
                name = volume_name(present[index])
                if name != record["names"][kind]:
                    raise slots.SlotError(f"s{index} 上的卷是 {name}，不是 {record['names'][kind]}；拒绝删除")
            for index, kind in plan:
                if index in slots.ORIGINAL_SLICES:
                    # 原机分区不删除，清空并改回原机卷名（覆盖 s1s2 安装时卷名是系统名）
                    slots_device.wipe_slice(ctx, flow.rd, index,
                                            on_deleted=lambda n=index: _update(lambda s: slots.mark_formatted(s, n)))
                    native = slots.NATIVE_NAMES_BY_SLICE[index]
                    if volume_name(next(v for v in Apfs(ctx).volumes() if v[0] == index)) != native:
                        Apfs(ctx).update_superblocks({index: {"name": native}}, write=True)
                    _update(lambda s, n=index: slots.mark_formatted(s, n))
                    print(f"s{index} 已清空（原机分区不删除）")
                    continue
                name = volume_name(present[index])
                slots_device.delete_slice(ctx, flow.rd, index)
                _update(lambda s, n=index: slots.mark_formatted(s, n))
                print(f"s{index}（{name}）已删除")
        finally:
            flow.close()
    def apply(s):
        s = slots.remove_system(s, args.id)
        s["identified"] = {k: v for k, v in s.get("identified", {}).items()
                           if int(k) not in (record["system"], record["data"]) or int(k) == 1}
        return s
    _update(apply)
    shutil.rmtree(workdir_of(args.id), ignore_errors=True)
    print(f"系统 {args.id} 已删除")
    return 0


def cmd_adopt(args):
    """认领设备上已装好、但没有记录的系统：System 只读检查版本，Data 写入新系统编号。"""
    from . import slots_device
    from .slots_device import volume_name
    from .apfs import Apfs
    version = args.version
    if version not in slots.VERSION_TARGETS:
        raise slots.SlotError(f"版本 {version} 不可安装")
    system, data = _parse_slice(args.system), _parse_slice(args.data)
    state = _state()
    config = slots.default_config(version)
    sid = slots.next_id(state, version)
    slots.new_system(state, version, system, data, config)      # 只做分区检查
    ctx, flow = _device_flow("adopt")
    try:
        present = {v[0]: v for v in Apfs(ctx).volumes()}
        missing = [n for n in (system, data) if n not in present]
        if missing:
            raise slots.SlotError(f"设备上没有 s{missing[0]}")
        names = {"system": volume_name(present[system]), "data": volume_name(present[data])}
        config["data_protection"] = "encrypted" if Apfs(ctx).enc_state(present[data][2]) == "encrypted" else "none"
        info = slots_device.adopt_slice(ctx, flow.rd, system, "Sys", sid, encrypted=False)
        if info["version"] != version:
            raise slots.SlotError(f"s{system} 的版本为 {info['build']}，不是 iOS {version}，拒绝认领")
        slots_device.adopt_slice(ctx, flow.rd, data, "Data", sid,
                                 encrypted=config["data_protection"] == "encrypted")
    finally:
        flow.close()
    holder = {}

    def apply(s):
        new, holder["id"] = slots.adopt_system(s, version, system, data, names, config)
        return new
    _update(apply)
    print(f"已认领为 {holder['id']}：s{system} / s{data}（配置按目标默认，启动前会重建启动包）")
    return 0


# ---------------------------------------------------------------- 安装、启动

def cmd_install(args):
    """安装（建卷、写系统、补丁）后构建启动包。记账由各阶段完成。"""
    slots.get_system(_state(), args.id)
    keep = ["--keep-data"] if args.keep_data else []
    for stage in (["install", "--system", args.id, *keep], ["build", "--system", args.id]):
        code = _patcher(stage)
        if code:
            return code
    return 0


def cmd_rebuild(args):
    record = slots.get_system(_state(), args.id)
    if not record["installed"]:
        raise slots.SlotError(f"{args.id} 未装，没有可重建的启动包")
    return _patcher(["build", "--system", args.id])


def cmd_boot(args):
    """启动。启动包缺失或与系统配置不符时，boot 阶段会先重建。"""
    state = _state()
    if args.id == slots.NATIVE:
        # 原机 12 在 s1，不经系统记录；LLB 换成 logo 后靠它从 DFU 启动
        if slots.content_of(state, slots.ORIGINAL_SLICES[0]) != slots.purpose(slots.NATIVE, "Sys"):
            raise slots.SlotError("s1 不是原机 12 的 System，不能按 12 启动")
        from core.boot12 import boot
        from core.log import Die
        try:
            return boot()
        except Die as exc:
            raise slots.SlotError(f"启动失败：{exc}")
    record = slots.get_system(state, args.id)
    if not record["installed"]:
        raise slots.SlotError(f"{args.id} 未装，不能启动")
    return _patcher(["boot", "--system", args.id])


# ---------------------------------------------------------------- 命令行

def _config_args(parser):
    parser.add_argument("--features", default=None, help="逗号分隔，整体替换 feature")
    parser.add_argument("--jailbreak-mode", choices=["rootless", "rootful"], default=None)
    parser.add_argument("--data-protection", choices=["encrypted", "none"], default=None)
    parser.add_argument("--bootargs", default=None)


def build_parser():
    p = argparse.ArgumentParser(prog="refract.py slots", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--target", choices=sorted(set(slots.VERSION_TARGETS.values())),
                   help="设备操作（识别、删除、快照等）使用的目标，决定 ramdisk 端口；默认设备的第一个系统")
    experimental_help = "安装、重建、启动实验性目标的系统（透传给 refract.py 各阶段）"
    p.add_argument("--allow-experimental", action="store_true", help=experimental_help)
    sub = p.add_subparsers(dest="action", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_list)
    sub.add_parser("status").set_defaults(fn=cmd_list, json=False)
    n = sub.add_parser("new")
    n.add_argument("version")
    n.add_argument("--slices", default=None, help="分区号，如 4/5；缺省覆盖 s1s2 安装（1/2），s1/s2 被占时取最小空号")
    n.add_argument("--name", default=None, help="系统名称（System 卷名，Data 卷为「名称 - Data」）；缺省如 iOS 15")
    _config_args(n)
    n.set_defaults(fn=cmd_new)
    st = sub.add_parser("set")
    st.add_argument("id")
    st.add_argument("--slices", default=None, help="改分区（仅未装时）")
    _config_args(st)
    st.set_defaults(fn=cmd_set)
    rn = sub.add_parser("rename", help="改系统名称；设备上已有的卷一起改名（需要 ramdisk）")
    rn.add_argument("id")
    rn.add_argument("name")
    rn.set_defaults(fn=cmd_rename)
    sub.add_parser("identify").set_defaults(fn=cmd_identify)
    i = sub.add_parser("install")
    i.add_argument("id")
    i.add_argument("--keep-data", action="store_true", help="实验性：不重建 Data 卷（未在设备上验证）")
    i.set_defaults(fn=cmd_install)
    rb = sub.add_parser("rebuild")
    rb.add_argument("id")
    rb.set_defaults(fn=cmd_rebuild)
    bt = sub.add_parser("boot")
    bt.add_argument("id", help="系统编号，或 12（原机）")
    bt.set_defaults(fn=cmd_boot)
    for action in (i, rb, bt):
        # 写在动作后面也认（slots install X --allow-experimental）；SUPPRESS 让没写时不覆盖前面的值
        action.add_argument("--allow-experimental", action="store_true", default=argparse.SUPPRESS,
                            help=experimental_help)
    dl = sub.add_parser("delete")
    dl.add_argument("id")
    dl.set_defaults(fn=cmd_delete)
    ad = sub.add_parser("adopt")
    ad.add_argument("version")
    ad.add_argument("system", help="System 分区，如 s4")
    ad.add_argument("data", help="Data 分区，如 s5")
    ad.set_defaults(fn=cmd_adopt)
    f = sub.add_parser("format")
    f.add_argument("slice")
    f.set_defaults(fn=cmd_format)
    sub.add_parser("snapshot").set_defaults(fn=cmd_snapshot)
    sub.add_parser("verify").set_defaults(fn=cmd_verify)
    sub.add_parser("rebind-device").set_defaults(fn=cmd_rebind_device)
    return p


def main(argv=None):
    global TARGET, ALLOW_EXPERIMENTAL
    args = build_parser().parse_args(argv)
    if args.target:
        TARGET = args.target
    ALLOW_EXPERIMENTAL = bool(getattr(args, "allow_experimental", False))
    try:
        return args.fn(args)
    except (slots.SlotError, donors.DonorError) as exc:
        print(f"[!] {exc}", file=sys.stderr)
        return 2
