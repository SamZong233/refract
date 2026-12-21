// A8 (ARMv8.0) 用户态 LSE/LDAPR 模拟。从 handle_uncategorized 的 EL0 分支进入：
// x19 = arm_saved_state64*，[sp,#0x24] = 已 copyin 的指令，x8/w9/CMP_W 是原路径要用的值。
// CMP_W：原分支比较 UDF 常量用的寄存器（tvOS 16 J42d 是 w21，iPadOS 15 J81 是 w20）。
// LSE_EXT：另外模拟 CASP、LDAPUR/STLUR 族（RCPC2）、LDRAA/LDRAB（keysOff 下当 LDR）、DIT 读写，
// 给 arm64e 改写后剩下的指令（macOS 用户态用）。FP16_EMU：其余未认出的指令交给 fp16_emul.c 试标量半精度。
// 内存访问用 LDAXR/STLXR 直接作用于用户地址；缺页由 copyio 恢复表里登记的区间交给 vm_fault，
// 解决不了就跳 _lse_recover，回到原来的 SIGILL 路径。
#ifndef CMP_W
#define CMP_W w21
#endif
// A8 没有 PAN：EL1 对用户给的地址做 LDAXR/STLR/LDR 时，地址若指向内核就成了任意内核读写。
// 每次经模拟地址访存之前（含 imm 偏移、写回计算之后）都要过这个检查：忽略顶字节（TBI 标签），
// 低 56 位必须 < 2^47 - 16。bit 55 为 0 的地址只可能走 TTBR0（用户页表），且一次最多访问
// 16 字节（CASP X 对）也不会越过 2^47；用户 VA 上限远低于此（macOS arm64 MACH_VM_MAX_ADDRESS
// 0x7ffffe000000，iOS 更低），超出部分 TTBR0 下本就是翻译错误，交给 copyio 恢复。
// 不合格直接回 SIGILL 路径。用 x9/x13 作临时寄存器。
.macro CHECK_USER reg
    and x9, \reg, #0x00ffffffffffffff
    movz x13, #0xfff0
    movk x13, #0xffff, lsl #16
    movk x13, #0x7fff, lsl #32
    cmp x9, x13
    b.hs .Lrecover
.endm
// LDAXR/STLXR/LDAR/STLR/LDAXP 在 EL1 遇到不对齐的地址是对齐异常，不一定能经 copyio 恢复；
// 原生 LSE 不对齐本来就出错，这里直接回 SIGILL 路径。unit << size 为访问字节数。
.macro CHECK_ALIGN reg, unit
    mov x9, #\unit
    lsl x9, x9, x1
    sub x9, x9, #1
    tst \reg, x9
    b.ne .Lrecover
.endm
.text
.p2align 2
.globl _lse_entry
_lse_entry:
    stp x8, x9, [sp, #-0x20]!
    ldr w10, [x19]
    cmp w10, #0x15                  // 只处理 64 位线程
    b.ne .Lfail
    ldr w0, [sp, #0x44]             // 指令
    ubfx x1, x0, #30, #2            // size
    ubfx x2, x0, #16, #5            // Rs
    ubfx x3, x0, #5, #5             // Rn
    and x4, x0, #31                 // Rt
    add x10, x19, #8                // x[0]
    cmp x3, #31
    b.ne 1f
    ldr x5, [x19, #0x100]           // Rn==31 -> SP
    b 2f
1:  ldr x5, [x10, x3, lsl #3]
2:  mov x6, #0                      // Xs
    cmp x2, #31
    b.eq 3f
    ldr x6, [x10, x2, lsl #3]
3:  mov x7, #0                      // Xt
    cmp x4, #31
    b.eq 4f
    ldr x7, [x10, x4, lsl #3]
4:  // mask / sign shift
    mov x11, #8
    lsl x11, x11, x1                // bits
    mov x15, #64
    sub x15, x15, x11               // 64-bits
    mov x17, #-1
    lsr x17, x17, x15               // mask
    // 分类
    mov w12, #0x0c00
    movk w12, #0x3f20, lsl #16
    and w12, w0, w12
    movz w13, #0x3820, lsl #16
    cmp w12, w13
    b.eq .Lamo
    mov w12, #0x7c00
    movk w12, #0x3fa0, lsl #16
    and w12, w0, w12
    mov w13, #0x7c00
    movk w13, #0x08a0, lsl #16
    cmp w12, w13
#ifdef LSE_EXT
    b.ne .Lclass_ext
#else
    b.ne .Lfail
#endif
    mov x14, #16                    // 16 = CAS
    b .Lgo
#ifdef LSE_EXT
.Lclass_ext:
    // DIT（ARMv8.4，corecrypto 读写）：A8 没有。读恒为已开（corecrypto 置位后读回校验，不符就 abort），写忽略
    and w12, w0, #0xffffffe0
    mov w13, #0x42a0
    movk w13, #0xd53b, lsl #16      // MRS Xt, DIT
    cmp w12, w13
    b.ne .Ldit_msr
    cmp x4, #31
    b.eq .Lskip
    mov x11, #0x1000000             // PSTATE.DIT
    str x11, [x10, x4, lsl #3]
    b .Lskip
.Ldit_msr:
    movk w13, #0xd51b, lsl #16      // MSR DIT, Xt
    cmp w12, w13
    b.eq .Lskip
    mov w12, #0xf0ff
    movk w12, #0xffff, lsl #16
    and w12, w0, w12
    mov w13, #0x405f
    movk w13, #0xd503, lsl #16      // MSR DIT, #imm
    cmp w12, w13
    b.eq .Lskip
    mov w12, #0x7c00                // CASP：0 sz 0010000 L 1 Rs o0 11111 Rn Rt
    movk w12, #0xbfa0, lsl #16
    and w12, w0, w12
    mov w13, #0x7c00
    movk w13, #0x0820, lsl #16
    cmp w12, w13
    b.ne 1f
    mov x14, #17                    // 17 = CASP
    b .Lgo
1:  mov w12, #0x0c00                // RCPC2：size 011001 opc 0 imm9 00 Rn Rt
    movk w12, #0x3f20, lsl #16
    and w12, w0, w12
    movz w13, #0x1900, lsl #16
    cmp w12, w13
    b.ne 2f
    mov x14, #18                    // 18 = STLUR/LDAPUR/LDAPURS
    b .Lgo
2:  mov w12, #0x0400                // LDRAA/LDRAB：11111000 M S 1 imm9 W 1 Rn Rt
    movk w12, #0xff20, lsl #16
    and w12, w0, w12
    mov w13, #0x0400
    movk w13, #0xf820, lsl #16
    cmp w12, w13
    b.ne .Lpac_class
    mov x14, #19                    // 19 = LDRAA/LDRAB
    b .Lgo
    // 非 HINT 编码的指针认证指令（arm64e JIT 运行时生成，构建期改写管不到）。A8 没有 PAC，
    // 指针从不签名：PAC*/AUT*/XPAC* 等于 NOP，带认证的跳转等于普通 BR/BLR/RET。
    // w8 = 等价的原生指令，.Lpac 能写就原地换掉再重执行，否则逐次模拟。
.Lpac_class:
    lsr w12, w0, #16
    mov w13, #0xdac1                // PACIA..AUTDZB、XPACI/XPACD：1 1 0 11010110 00001 opcode Rn Rd
    cmp w12, w13
    b.ne 1f
    ubfx w12, w0, #10, #6
    cmp w12, #17
    b.hi .Lfail
    mov w8, #0x201f
    movk w8, #0xd503, lsl #16       // NOP
    mov x14, #20                    // 20 = 无副作用，可原地换 NOP
    b .Lgo
1:  mov w12, #0xf800                // BRA*/BLRA*/RETA*：1101011 Z opc(3) 11111 00001 M Rn Rm
    movk w12, #0xfe1f, lsl #16
    and w12, w0, w12
    mov w13, #0x0800
    movk w13, #0xd61f, lsl #16
    cmp w12, w13
    b.ne 2f
    ubfx w12, w0, #21, #3           // 0 br，1 blr，2 ret
    cmp w12, #2
    b.hi .Lfail
    b.ne 3f
    tbnz w0, #24, .Lfail            // RET 没有 Z 形式
    mov w8, #0x03c0
    movk w8, #0xd65f, lsl #16       // RET
    mov x14, #21                    // 21 = 认证跳转
    b .Lgo
3:  lsl w8, w3, #5                  // BR/BLR Xn
    orr w8, w8, w12, lsl #21
    mov w13, #0xd61f0000
    orr w8, w8, w13
    mov x14, #21
    b .Lgo
2:  mov w12, #0xfc00                // PACGA Xd, Xn, Xm：没有原生等价，逐次模拟
    movk w12, #0xffe0, lsl #16
    and w12, w0, w12
    mov w13, #0x3000
    movk w13, #0x9ac0, lsl #16
    cmp w12, w13
    b.ne .Lfail
    mov x14, #22                    // 22 = PACGA
    b .Lgo
#endif
.Lamo:
    ubfx x14, x0, #12, #4           // o3:opc, 0..7 ld<op>, 8 swp, 12 ldapr
    cmp x14, #8
    b.ls .Lgo
    cmp x14, #12
    b.ne .Lfail
    cmp x2, #31                     // ldapr 要求 Rs==31
    b.ne .Lfail

_lse_go:
.Lgo:
.globl _lse_ll_start
_lse_ll_start:
#ifdef LSE_EXT
    cmp x14, #17
    b.lo .Lll_chk
    add x10, x19, #8
    cmp x14, #18
    b.eq .Lrcpc
    cmp x14, #19
    b.eq .Lldra
    b.hi .Lpac
    // CASP：Rs/Rt 必须是偶数，X30 配 XZR 的少见组合交回 SIGILL
    cmp x2, #30
    b.hs .Lfail
    cmp x4, #30
    b.hs .Lfail
    CHECK_USER x5
    CHECK_ALIGN x5, 8               // 一对 W 8 字节、一对 X 16 字节
    add x9, x10, x2, lsl #3
    ldp x6, x11, [x9]               // Xs, Xs+1
    add x9, x10, x4, lsl #3
    ldp x7, x13, [x9]               // Xt, Xt+1
    cbnz x1, .Lcaspx
.Lcaspw:
    ldaxp w12, w8, [x5]
    cmp w12, w6
    ccmp w8, w11, #0, eq
    b.ne .Lcasp_ne
    stlxp w16, w7, w13, [x5]
    cbnz w16, .Lcaspw
    b .Lcasp_wb
.Lcaspx:
    ldaxp x12, x8, [x5]
    cmp x12, x6
    ccmp x8, x11, #0, eq
    b.ne .Lcasp_ne
    stlxp w16, x7, x13, [x5]
    cbnz w16, .Lcaspx
    b .Lcasp_wb
.Lcasp_ne:
    clrex
.Lcasp_wb:
    add x9, x10, x2, lsl #3         // Rs:Rs+1 <- 旧值
    stp x12, x8, [x9]
    b 62f
.Lrcpc:
    sbfx x9, x0, #12, #9            // imm9
    add x5, x5, x9
    CHECK_USER x5                   // 加偏移之后再查
    CHECK_ALIGN x5, 1               // 用 LDAR/STLR 代替，须自然对齐
    ubfx x9, x0, #22, #2            // opc：0 stlur，1 ldapur，2 ldapurs(64)，3 ldapurs(32)
    cmp x9, #2
    b.lo 3f
    cmp x1, #3                      // size 3 的 ldapurs 未分配
    b.eq .Lfail
    cmp x9, #3
    b.ne 3f
    cmp x1, #2                      // size 2 的 ldapurs(32) 未分配
    b.eq .Lfail
3:  cbz x9, .Lstlur
    cmp x1, #0
    b.eq 4f
    cmp x1, #1
    b.eq 5f
    cmp x1, #2
    b.eq 6f
    ldar x12, [x5]
    b 7f
4:  ldarb w12, [x5]
    b 7f
5:  ldarh w12, [x5]
    b 7f
6:  ldar w12, [x5]
7:  cmp x9, #1
    b.eq .Lrcpc_wb
    lslv x12, x12, x15              // 符号扩展到 64 位
    asrv x12, x12, x15
    cmp x9, #3
    b.ne .Lrcpc_wb
    mov w12, w12                    // 目标是 Wt：清高 32 位
.Lrcpc_wb:
    cmp x4, #31
    b.eq 62f
    str x12, [x10, x4, lsl #3]
    b 62f
.Lstlur:
    cmp x1, #0
    b.eq 4f
    cmp x1, #1
    b.eq 5f
    cmp x1, #2
    b.eq 6f
    stlr x7, [x5]
    b 62f
4:  stlrb w7, [x5]
    b 62f
5:  stlrh w7, [x5]
    b 62f
6:  stlr w7, [x5]
    b 62f
.Lldra:
    ubfx x9, x0, #12, #9            // S:imm9，按 8 字节缩放
    ubfx x8, x0, #22, #1
    orr x9, x9, x8, lsl #9
    sbfx x9, x9, #0, #10
    add x5, x5, x9, lsl #3
    CHECK_USER x5                   // 加偏移之后再查（写回的也是这个值）
    ldr x12, [x5]
    cmp x4, #31
    b.eq 8f
    str x12, [x10, x4, lsl #3]
8:  tbz x0, #11, 62f                // W：写回基址
    cmp x3, #31
    b.ne 9f
    str x5, [x19, #0x100]
    b 62f
9:  str x5, [x10, x3, lsl #3]
    b 62f
.Lpac:
    cmp x14, #22
    b.eq .Lpacga
    ldr x11, [x19, #0x108]          // pc
    CHECK_USER x11                  // EL0 的 PC 本应是用户地址；AT S1E0W 也只认 EL0 可写，这里再兜一层
    mrs x9, daif                    // AT 结果在 PAR_EL1，关中断免得被别处的 AT 覆盖
    msr daifset, #3
    at s1e0w, x11                   // 用户态可写（MAP_JIT 的 JIT 区）才原地改
    isb
    mrs x12, par_el1
    msr daif, x9
    tbnz x12, #0, .Lpac_emu
    str w8, [x11]                   // 在 LL 区间里：缺页交给 copyio 恢复
    dc cvau, x11
    dsb ish
    ic ivau, x11
    dsb ish
    isb
    b .Lretry                       // PC 不动，重新执行原生指令
.Lpac_emu:
    cmp x14, #20
    b.eq 62f                        // PAC/AUT/XPAC：PC+4
    ubfx x12, x0, #21, #3
    cmp x12, #2
    b.ne 1f
    ldr x13, [x10, #30 * 8]         // RETA*：PC <- X30
    b 3f
1:  mov x13, x5                     // BRA*/BLRA*：PC <- Xn
    cbz x12, 3f
    add x9, x11, #4                 // BLRA*：X30 <- PC+4（Xn 先取过）
    str x9, [x10, #30 * 8]
3:  str x13, [x19, #0x108]
    b .Lretry
.Lpacga:
    eor x12, x5, x6, ror #23        // 只要求同输入同输出：Xd 高 32 位放散列，低 32 位清零
    movz x13, #0x7c15
    movk x13, #0x7f4a, lsl #16
    movk x13, #0x79b9, lsl #32
    movk x13, #0x9e37, lsl #48
    mul x12, x12, x13
    and x12, x12, #0xffffffff00000000
    cmp x4, #31
    b.eq 62f
    str x12, [x10, x4, lsl #3]
    b 62f
.Lretry:
    add sp, sp, #0x20
    b _lse_done
#endif
.Lll_chk:
    CHECK_USER x5                   // LSE 原子/CAS/LDAPR：进 LL/SC 循环之前查一次（x5 在循环里不变）
    CHECK_ALIGN x5, 1
.Lll:
    cmp x1, #0
    b.eq 10f
    cmp x1, #1
    b.eq 11f
    cmp x1, #2
    b.eq 12f
    ldaxr x12, [x5]
    b 20f
10: ldaxrb w12, [x5]
    b 20f
11: ldaxrh w12, [x5]
    b 20f
12: ldaxr w12, [x5]
20: // x12 = old（零扩展），算 x13 = new
    cmp x14, #16
    b.eq 30f
    cmp x14, #12
    b.eq 40f                        // ldapr：不写
    cmp x14, #8
    b.eq 28f
    cmp x14, #0
    b.eq 21f
    cmp x14, #1
    b.eq 22f
    cmp x14, #2
    b.eq 23f
    cmp x14, #3
    b.eq 24f
    cmp x14, #5
    b.ls 25f                        // 4 smax / 5 smin
    and x10, x12, x17               // 6 umax / 7 umin
    and x11, x6, x17
    cmp x10, x11
    cmp x14, #6
    b.ne 27f
    and x10, x12, x17
    cmp x10, x11
    csel x13, x12, x6, hi
    b 50f
27: and x10, x12, x17
    cmp x10, x11
    csel x13, x12, x6, lo
    b 50f
25: lslv x10, x12, x15
    asrv x10, x10, x15
    lslv x11, x6, x15
    asrv x11, x11, x15
    cmp x10, x11
    cmp x14, #4
    b.ne 26f
    lslv x10, x12, x15
    asrv x10, x10, x15
    cmp x10, x11
    csel x13, x12, x6, gt
    b 50f
26: lslv x10, x12, x15
    asrv x10, x10, x15
    cmp x10, x11
    csel x13, x12, x6, lt
    b 50f
21: add x13, x12, x6
    b 50f
22: bic x13, x12, x6
    b 50f
23: eor x13, x12, x6
    b 50f
24: orr x13, x12, x6
    b 50f
28: mov x13, x6                     // swp
    b 50f
30: and x10, x6, x17                // cas：old == Xs ?
    cmp x12, x10
    b.ne 40f
    mov x13, x7
50: cmp x1, #0
    b.eq 51f
    cmp x1, #1
    b.eq 52f
    cmp x1, #2
    b.eq 53f
    stlxr w16, x13, [x5]
    b 54f
51: stlxrb w16, w13, [x5]
    b 54f
52: stlxrh w16, w13, [x5]
    b 54f
53: stlxr w16, w13, [x5]
54: cbnz w16, .Lll
    b 60f
40: clrex
.globl _lse_ll_end
_lse_ll_end:
60: // 写回结果
    add x10, x19, #8
    cmp x14, #16
    b.ne 61f
    cmp x2, #31                     // cas：Rs <- old
    b.eq 62f
    str x12, [x10, x2, lsl #3]
    b 62f
61: cmp x4, #31                     // 其余：Rt <- old
    b.eq 62f
    str x12, [x10, x4, lsl #3]
.Lskip:
62: ldr x10, [x19, #0x108]
    add x10, x10, #4
    str x10, [x19, #0x108]
    add sp, sp, #0x20
.globl _lse_done
_lse_done:
    nop                             // b handle_uncategorized 尾声（栈保护检查 + ret）

#ifdef FP16_EMU
.Lfail:                             // 标量半精度（fp16_emul.c）：处理了就 PC+4 返回
    str x30, [sp, #0x10]
    mov x0, x19
    ldr w1, [sp, #0x44]
    bl refract_fp16                 // ELF 符号无前导下划线
    ldr x30, [sp, #0x10]
    cbnz w0, .Lskip
#endif
.globl _lse_recover
_lse_recover:                       // LL/SC 区间缺页恢复：直接回 SIGILL 路径
.Lrecover:                          // 地址检查不过（CHECK_USER）也走这里，不试 FP16
#ifndef FP16_EMU
.Lfail:
#endif
    ldp x8, x9, [sp], #0x20
    cmp w9, CMP_W
.globl _lse_back
_lse_back:
    nop                             // b 原 0x...c3ec

.p2align 3
.globl _lse_table
_lse_table:
    .space 0x18 * 11
