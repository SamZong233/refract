"""为 lse_tramp 生成的每种跳板"形状"造验证代码（tools/lse_tramp/lse_check.c、fp16_check.c 用），可选核对构建结果。只读。

用法：
  .venv/bin/python tools/lse_tramp/gen.py <未打跳板的 dyld 目录> [--compare <构建出的 dyld 目录>] [--out <目录>]

未打跳板的缓存：本补丁之前构建的 build/systems/<系统>/macos-userland/System/Library/dyld，或把 lse_tramp 从 ports/j81.py 的
dsc_patches 临时去掉后重建。--compare 核对构建出的缓存：代码签名之外，每个不同的字都必须是计划里的跳转或跳板，计划里的字一个不少。

输出（默认 build/lse_tramp/）：lse.S/lse.h、fp16.S/fp16.h。每种形状一组函数，载入全部寄存器、只执行一处、再全部存回：
  nat：原指令（Mac 上是真指令，A8X 上是内核模拟）；det：`b 跳板` + 跳板（与缓存里逐字相同，回跳改成跳到出口）；nop：空（扣掉框架开销）。
形状相同的地方，跳板除回跳外逐字相同（含临时寄存器与栈上保存），所以每种形状验证一次即覆盖全部地方。
"""
import argparse
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from patches.device.t7001.macos12.impl.rootfs import lse_tramp as L     # noqa: E402

KIND = {"cas": 0, "swp": 1, "ldadd": 2, "casp": 3, "ldclr": 4, "ldeor": 5, "ldset": 6}


def norm(words, blk, va):
    """回跳（跳到原指令下一条）换成 None，其余字原样：同形状的跳板据此逐字比较。"""
    out = []
    for i, w in enumerate(words):
        if (w >> 26) == 5:
            off = (w & 0x3FFFFFF) << 2
            off = off - (1 << 28) if off & (1 << 27) else off
            if blk + 4 * i + off == va + 4:
                out.append(None)
                continue
        out.append(w)
    return tuple(out)


def frame(fp):
    """序言/尾声：x0 指向状态。LSE 状态 264 字节：r[0..30] 在 8*i，sp 248，nzcv 256；
    FP16 状态 800 字节：另有 fpsr 264、fpcr 272、v[0..31] 在 288+16*i。x18 不载入也不比较（平台保留）。"""
    ints_in = "".join(f"    ldp x{i}, x{i+1}, [x0, #{8*i}]\n" for i in range(1, 17, 2)) + "    ldr x17, [x0, #136]\n" + \
        "".join(f"    ldp x{i}, x{i+1}, [x0, #{8*i}]\n" for i in range(19, 29, 2))
    ints_out = "".join(f"    stp x{i}, x{i+1}, [x0, #{8*i}]\n" for i in range(1, 17, 2)) + "    str x17, [x0, #136]\n" + \
        "".join(f"    stp x{i}, x{i+1}, [x0, #{8*i}]\n" for i in range(19, 29, 2))
    size = 176 if fp else 112
    pro = f"    stp x29, x30, [sp, #-{size}]!\n    mov x29, sp\n" + \
        "".join(f"    stp x{i}, x{i+1}, [sp, #{16 + 8*(i-19)}]\n" for i in range(19, 29, 2)) + \
        ("".join(f"    stp d{i}, d{i+1}, [sp, #{112 + 8*(i-8)}]\n" for i in range(8, 16, 2)) if fp else "") + \
        "    str x0, [sp, #96]\n    ldr x1, [x0, #256]\n    msr nzcv, x1\n"
    if fp:
        pro += "    ldr x1, [x0, #264]\n    msr fpsr, x1\n    ldr x1, [x0, #272]\n    msr fpcr, x1\n" + \
            "".join(f"    ldp q{i}, q{i+1}, [x0, #{288 + 16*i}]\n" for i in range(0, 32, 2))
    pro += ints_in + "    ldr x0, [x0]\n"
    epi = "    str x0, [sp, #104]\n    ldr x0, [sp, #96]\n" + ints_out + "    str x29, [x0, #232]\n    str x30, [x0, #240]\n"
    if fp:
        epi += "".join(f"    stp q{i}, q{i+1}, [x0, #{288 + 16*i}]\n" for i in range(0, 32, 2)) + \
            "    mrs x1, fpsr\n    str x1, [x0, #264]\n"
    epi += "    mov x1, sp\n    str x1, [x0, #248]\n    mrs x1, nzcv\n    str x1, [x0, #256]\n    ldr x1, [sp, #104]\n    str x1, [x0]\n" + \
        "".join(f"    ldp x{i}, x{i+1}, [sp, #{16 + 8*(i-19)}]\n" for i in range(19, 29, 2)) + \
        ("".join(f"    ldp d{i}, d{i+1}, [sp, #{112 + 8*(i-8)}]\n" for i in range(8, 16, 2)) if fp else "") + \
        f"    ldp x29, x30, [sp], #{size}\n    ret\n"
    return pro, epi


def emit(shapes, prefix, fp, path):
    pro, epi = frame(fp)
    s = [".text", ".p2align 4"]
    for k, sh in enumerate(shapes):
        f = lambda n: f"_{prefix}{k}_{n}"      # noqa: E731
        s += [f".globl {f(n)}" for n in ("nat", "det", "nop")]
        s += [".p2align 4", f"{f('nat')}:", pro, f"    .inst {sh['word']:#010x}", epi]
        # 测试里跳板紧跟在 `b 跳板` 之后，回跳都改成跳到标号 9（出口）；内部的 cbnz 是相对跳转，与缓存里一致
        body = []
        for i, w in enumerate(sh["norm"]):
            body.append("    b 9f" if w is None else f"    .inst {w:#010x}")
        s += [".p2align 4", f"{f('det')}:", pro, "    b 8f", "8:"] + body + ["9:", epi]
        s += [".p2align 4", f"{f('nop')}:", pro, "    nop", epi]
    path.write_text("\n".join(s) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dyld")
    ap.add_argument("--compare")
    ap.add_argument("--out", default=str(ROOT / "build/lse_tramp"))
    a = ap.parse_args()
    names = sorted(n for n in os.listdir(a.dyld) if n.startswith("dyld_shared_cache_arm64e") and not n.endswith((".map", ".symbols")))
    paths = [os.path.join(a.dyld, n) for n in names]
    plan = L.plan(paths)
    print(f"计划：{len(plan)} 处（LSE/CAS/CASP {sum(p[5] == 'lse' for p in plan)}，FP16 {sum(p[5] == 'fp16' for p in plan)}）")

    lse, fp16 = {}, {}
    for va, w, jump, blk, words, kind, d, x, image in plan:
        n = norm(words, blk, va)
        if kind == "lse":
            tmp, spill = x
            dead = sum(1 << r for r in tmp if r not in spill)
            key = (w, n, dead)
            lse.setdefault(key, dict(word=w, norm=n, dead=dead, spill=sum(1 << r for r in spill), d=d, va=va, image=image, count=0))["count"] += 1
        else:
            dead = x[0] if d["kind"] == "fmovi" and not x[1] else -1
            key = (w, n, dead)
            fp16.setdefault(key, dict(word=w, norm=n, dead=dead, d=d, va=va, image=image, count=0))["count"] += 1
    lse, fp16 = list(lse.values()), list(fp16.values())
    print(f"形状：LSE/CAS/CASP {len(lse)} 种，FP16 {len(fp16)} 种")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    emit(lse, "k", False, out / "lse.S")
    emit(fp16, "f", True, out / "fp16.S")
    h = ["// tools/lse_tramp/gen.py 生成", "typedef void (*fn)(void*);",
         "typedef struct{const char*name;fn nat,det,nop;int kind,sf,acq,rel,s,t,n,sz;unsigned dead,spill;unsigned long long va;int count;}site;"]
    h += [f"extern void k{k}_nat(void*),k{k}_det(void*),k{k}_nop(void*);" for k in range(len(lse))]
    h.append("static const site SITES[]={")
    for k, sh in enumerate(lse):
        d = sh["d"]
        name = f"{sh['image'].split('/')[-1]} {sh['va']:#x}"
        h.append(f' {{"{name}",k{k}_nat,k{k}_det,k{k}_nop,{KIND[d["kind"]]},{int(d["sf"])},{int(d["acq"])},{int(d["rel"])},'
                 f'{d["s"]},{d["t"]},{d["n"]},{d.get("size", 3 if d["sf"] else 2)},{sh["dead"]:#x}u,{sh["spill"]:#x}u,{sh["va"]:#x}ull,{sh["count"]}}},')
    h.append(f"}};\n#define NSITES {len(lse)}")
    (out / "lse.h").write_text("\n".join(h) + "\n")
    h = ["// tools/lse_tramp/gen.py 生成", "typedef void (*fn)(void*);",
         "typedef struct{const char*name;fn nat,det,nop;int kind,n,m,d,dead;int count;}site;"]
    h += [f"extern void f{k}_nat(void*),f{k}_det(void*),f{k}_nop(void*);" for k in range(len(fp16))]
    h.append("static const site SITES[]={")
    for k, sh in enumerate(fp16):
        d = sh["d"]
        name = f"{sh['image'].split('/')[-1]} {sh['va']:#x}"
        h.append(f' {{"{name}",f{k}_nat,f{k}_det,f{k}_nop,{0 if d["kind"] == "fcmp" else 1},{d.get("n", 0)},{d.get("m", 0)},'
                 f'{d.get("d", 0)},{sh["dead"]},{sh["count"]}}},')
    h.append(f"}};\n#define NSITES {len(fp16)}")
    (out / "fp16.h").write_text("\n".join(h) + "\n")
    print("已写出", out)

    if a.compare:
        want = {}
        for va, w, jump, blk, words, *_ in plan:
            want[va] = (w, jump)
            for i, x in enumerate(words):
                want[blk + 4 * i] = (0, x)
        orig, new = L.Cache(paths), L.Cache([os.path.join(a.compare, n) for n in names])
        bad = 0
        for fo, fn_ in zip(orig.f, new.f):
            if len(fo) != len(fn_):
                print("大小不同"); bad += 1; continue
            so = struct.unpack_from("<Q", fo, 0x28)[0]           # 代码签名之前的部分
            maps = L._maps(fo)
            import numpy as np
            wa = np.frombuffer(fo, dtype="<u4", count=so // 4)
            wb = np.frombuffer(fn_, dtype="<u4", count=so // 4)
            for i in np.flatnonzero(wa != wb):
                off = int(i) * 4
                va = next((m + off - o for m, s, o in maps if o <= off < o + s), None)
                if va is None or want.pop(va, None) != (int(wa[i]), int(wb[i])):
                    bad += 1
                    if bad <= 10:
                        print(f"  意外改动：偏移 {off:#x} {int(wa[i]):#010x} -> {int(wb[i]):#010x}")
        if want:
            print(f"  计划里有 {len(want)} 个字没有出现在构建结果里")
        print("核对：" + ("一致" if not bad and not want else "不一致"))
        sys.exit(1 if bad or want else 0)


if __name__ == "__main__":
    main()
