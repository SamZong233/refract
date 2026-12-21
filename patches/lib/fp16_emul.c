/* ARMv8.0（A8/A8X）内核里模拟用户态标量半精度（FEAT_FP16）指令，从 lse_emul.S 的失败路径调用。
 *
 * 半精度操作数先精确转成单精度（v8.0 就有的 FCVT），在单精度里算完再舍入回半精度：加减乘除开方的
 * 两次舍入无害（24 ≥ 2·11+2）；FMADD 系在双精度里算（乘积精确，一次舍入），转回半精度同理无害。
 * 舍入模式、DN、FZ 取线程 FPCR，异常标志并回线程 FPSR。
 *
 * ctx 是 arm_context：+0 flavor（0x15 = 64 位），+8 x0..x30，+0x108 pc，+0x110 cpsr，
 * +0x140 q0..q31，+0x340 fpsr，+0x344 fpcr。进入内核时整套 NEON 已存进来、FPCR 已清零，
 * 返回用户态时从这里恢复，所以这里可以直接用浮点寄存器。处理了返回 1（调用方 PC+4），否则 0（SIGILL）。
 */
#include <stdint.h>

#define FLAVOR64 0x15
#define X(c, n) ((uint64_t *)((c) + 8))[n]
#define CPSR(c) (*(uint32_t *)((c) + 0x110))
#define Q(c, n) ((uint64_t *)((c) + 0x140 + 16 * (n)))
#define FPSR(c) (*(uint32_t *)((c) + 0x340))
#define FPCR(c) (*(uint32_t *)((c) + 0x344))

typedef __fp16 half;

static inline uint64_t rd_x(uint8_t *c, unsigned n) { return n == 31 ? 0 : X(c, n); }
static inline void wr_x(uint8_t *c, unsigned n, uint64_t v, int sf) {
    if (n != 31)
        X(c, n) = sf ? v : (uint32_t)v;
}
static inline uint16_t rd_h(uint8_t *c, unsigned n) { return (uint16_t)Q(c, n)[0]; }
static inline void wr_h(uint8_t *c, unsigned n, uint16_t v) { Q(c, n)[0] = v; Q(c, n)[1] = 0; }

static inline float h2f(uint16_t b) { half h; __builtin_memcpy(&h, &b, 2); return (float)h; }
static inline uint16_t f2h(float f) { half h = (half)f; uint16_t b; __builtin_memcpy(&b, &h, 2); return b; }
static inline uint16_t d2h(double d) { half h = (half)d; uint16_t b; __builtin_memcpy(&b, &h, 2); return b; }
static inline int hnan(uint16_t b) { return (b & 0x7c00) == 0x7c00 && (b & 0x3ff); }
static inline int hsnan(uint16_t b) { return hnan(b) && !(b & 0x200); }

static int cond_holds(uint32_t nzcv, unsigned cond)
{
    int n = nzcv >> 31 & 1, z = nzcv >> 30 & 1, cy = nzcv >> 29 & 1, v = nzcv >> 28 & 1, r;
    switch (cond >> 1) {
    case 0: r = z; break;
    case 1: r = cy; break;
    case 2: r = n; break;
    case 3: r = v; break;
    case 4: r = cy && !z; break;
    case 5: r = n == v; break;
    case 6: r = n == v && !z; break;
    default: r = 1; break;
    }
    if ((cond & 1) && cond != 15)
        r = !r;
    return r;
}

/* sig：FCMPE/FCCMPE 遇到任何 NaN 都报 IOC；FCMP/FCCMP 只在 sNaN 时报 */
static uint32_t fcmp_flags(uint8_t *c, uint16_t a, uint16_t b, int sig)
{
    if (hnan(a) || hnan(b)) {
        if (sig || hsnan(a) || hsnan(b))
            FPSR(c) |= 1;       /* IOC */
        return 0x3u << 28;      /* C V */
    }
    float x = h2f(a), y = h2f(b);
    if (x == y)
        return 0x6u << 28;      /* Z C */
    return x < y ? 0x8u << 28 : 0x2u << 28;
}

/* NaN 结果：有 sNaN 先取 sNaN（静默化），否则第一个 qNaN；DN 置位给默认 NaN */
static uint16_t nan_result(uint8_t *c, uint16_t a, uint16_t b, int two)
{
    uint16_t r;
    if (hsnan(a) || (two && hsnan(b)))
        FPSR(c) |= 1;           /* IOC：有的路径没把 sNaN 送进 FCVT，这里补报 */
    if (FPCR(c) & (1u << 25))
        return 0x7e00;
    if (hsnan(a)) r = a;
    else if (two && hsnan(b)) r = b;
    else if (hnan(a)) r = a;
    else r = b;
    return r | 0x200;
}

/* FPMulAdd(addend, op1, op2) 的 NaN 处理：FPProcessNaNs3 先按 addend、op1、op2 找 sNaN，再同序找 qNaN；
 * addend 是 qNaN 且 op1×op2 为 ∞×0 时给默认 NaN。两种情况都报 IOC。有 NaN 时写 *r 并返回 1。 */
static int fma_nan(uint8_t *c, uint16_t acc, uint16_t a, uint16_t b, uint16_t *r)
{
    if (!hnan(acc) && !hnan(a) && !hnan(b))
        return 0;
    int inf_zero = (((a & 0x7fff) == 0x7c00) && !(b & 0x7fff)) || (!(a & 0x7fff) && ((b & 0x7fff) == 0x7c00));
    int snan = hsnan(acc) || hsnan(a) || hsnan(b);
    uint16_t n = hsnan(acc) ? acc : hsnan(a) ? a : hsnan(b) ? b : hnan(acc) ? acc : hnan(a) ? a : b;
    if (snan || inf_zero)
        FPSR(c) |= 1;           /* IOC */
    *r = ((FPCR(c) & (1u << 25)) || (!snan && inf_zero)) ? 0x7e00 : (n | 0x200);
    return 1;
}

static uint16_t minmax(uint8_t *c, unsigned op, uint16_t a, uint16_t b)
{
    int nm = op >= 6, mx = !(op & 1);
    if (nm) {                   /* FMAXNM/FMINNM：只有一边是 qNaN 时取数 */
        if (hnan(a) && !hsnan(a) && !hnan(b)) return b;
        if (hnan(b) && !hsnan(b) && !hnan(a)) return a;
    }
    if (hnan(a) || hnan(b))
        return nan_result(c, a, b, 1);
    float x = h2f(a), y = h2f(b);
    if (x == y)                 /* ±0：max 取 +0，min 取 -0 */
        return mx ? (a & b) : (a | b);
    return (mx ? x > y : x < y) ? a : b;
}

static uint16_t round_int(unsigned rm, float x)
{
    switch (rm) {
    case 0: return f2h(__builtin_roundevenf(x));
    case 1: return f2h(__builtin_ceilf(x));
    case 2: return f2h(__builtin_floorf(x));
    case 3: return f2h(__builtin_truncf(x));
    case 4: return f2h(__builtin_roundf(x));
    case 5: return f2h(__builtin_rintf(x));         /* FRINTX：不精确时报 IXC */
    default: return f2h(__builtin_nearbyintf(x));   /* FRINTI：当前舍入模式，不报 IXC */
    }
}

/* FCVT[NPMZA][SU]：按 rmode 取整后饱和转换（NaN 得 0，与硬件 FCVTZS/ZU 一致） */
static uint64_t to_int(float x, unsigned rm, int is_unsigned, int sf)
{
    switch (rm) {
    case 0: x = __builtin_roundevenf(x); break;
    case 1: x = __builtin_ceilf(x); break;
    case 2: x = __builtin_floorf(x); break;
    case 3: break;
    case 4: x = __builtin_roundf(x); break;
    }
    if (is_unsigned)
        return sf ? (uint64_t)x : (uint32_t)x;
    return sf ? (uint64_t)(int64_t)x : (uint32_t)(int32_t)x;
}

/* ---- 向量（.4h/.8h）：逐通道在单精度里算，Q=0 时高 64 位清零 ---- */
static inline uint16_t lane(uint8_t *c, unsigned n, unsigned i) { return ((uint16_t *)Q(c, n))[i]; }

static void wr_v(uint8_t *c, unsigned rd, const uint16_t *r, unsigned lanes)
{
    uint16_t *d = (uint16_t *)Q(c, rd);
    for (unsigned i = 0; i < 8; i++)
        d[i] = i < lanes ? r[i] : 0;
}

static int fcmp_lane(uint8_t *c, unsigned op, uint16_t a, uint16_t b)     /* 0 EQ 1 GE 2 GT；NaN 一律假 */
{
    if (hnan(a) || hnan(b)) {
        if (op || hsnan(a) || hsnan(b))         /* GE/GT 是信号比较：qNaN 也报 IOC */
            FPSR(c) |= 1;
        return 0;
    }
    float x = h2f(a), y = h2f(b);
    return op == 0 ? x == y : op == 1 ? x >= y : x > y;
}

/* 三操作数：U:a:opcode 选运算；成对运算把 n、m 拼成 2*lanes 个元素两两相邻取 */
static int vec_three(uint8_t *c, uint32_t w)
{
    unsigned rd = w & 31, rn = w >> 5 & 31, rm = w >> 16 & 31;
    unsigned lanes = (w >> 30 & 1) ? 8 : 4, op = (w >> 29 & 1) << 4 | (w >> 23 & 1) << 3 | (w >> 11 & 7);
    uint16_t a[16], b[8], r[8];
    for (unsigned i = 0; i < lanes; i++) { a[i] = lane(c, rn, i); a[lanes + i] = b[i] = lane(c, rm, i); }
    int pair = op == 0x10 || op == 0x12 || op == 0x16 || op == 0x18 || op == 0x1e;
    for (unsigned i = 0; i < lanes; i++) {
        uint16_t x = pair ? a[2 * i] : a[i], y = pair ? a[2 * i + 1] : b[i];
        float fx = h2f(x), fy = h2f(y);
        int nan = hnan(x) || hnan(y);
        switch (op) {
        case 0x00: case 0x10: r[i] = minmax(c, 6, x, y); break;          /* FMAXNM(P) */
        case 0x08: case 0x18: r[i] = minmax(c, 7, x, y); break;          /* FMINNM(P) */
        case 0x06: case 0x16: r[i] = minmax(c, 4, x, y); break;          /* FMAX(P) */
        case 0x0e: case 0x1e: r[i] = minmax(c, 5, x, y); break;          /* FMIN(P) */
        case 0x01: case 0x09: {                                          /* FMLA / FMLS */
            uint16_t acc = lane(c, rd, i), m = op == 0x09 ? x ^ 0x8000 : x;
            if (!fma_nan(c, acc, m, y, &r[i]))
                r[i] = d2h((double)h2f(acc) + (double)h2f(m) * (double)fy);
            break;
        }
        case 0x02: case 0x12: r[i] = nan ? nan_result(c, x, y, 1) : f2h(fx + fy); break;   /* FADD(P) */
        case 0x0a: r[i] = nan ? nan_result(c, x, y, 1) : f2h(fx - fy); break;              /* FSUB */
        case 0x1a: r[i] = nan ? nan_result(c, x, y, 1) : f2h(fx - fy) & 0x7fff; break;     /* FABD */
        case 0x13: r[i] = nan ? nan_result(c, x, y, 1) : f2h(fx * fy); break;              /* FMUL */
        case 0x03: {                                                                       /* FMULX：0×∞ = ±2 */
            int zi = (!(x & 0x7fff) && (y & 0x7fff) == 0x7c00) || ((x & 0x7fff) == 0x7c00 && !(y & 0x7fff));
            r[i] = nan ? nan_result(c, x, y, 1) : zi ? (0x4000 | ((x ^ y) & 0x8000)) : f2h(fx * fy);
            break;
        }
        case 0x17: r[i] = nan ? nan_result(c, x, y, 1) : f2h(fx / fy); break;              /* FDIV */
        case 0x07: r[i] = nan ? nan_result(c, x, y, 1) : f2h(2.0f - fx * fy); break;       /* FRECPS */
        case 0x0f: r[i] = nan ? nan_result(c, x, y, 1) : f2h((3.0f - fx * fy) / 2.0f); break;   /* FRSQRTS */
        case 0x04: r[i] = fcmp_lane(c, 0, x, y) ? 0xffff : 0; break;                          /* FCMEQ */
        case 0x14: r[i] = fcmp_lane(c, 1, x, y) ? 0xffff : 0; break;                          /* FCMGE */
        case 0x1c: r[i] = fcmp_lane(c, 2, x, y) ? 0xffff : 0; break;                          /* FCMGT */
        case 0x15: r[i] = fcmp_lane(c, 1, x & 0x7fff, y & 0x7fff) ? 0xffff : 0; break;        /* FACGE */
        case 0x1d: r[i] = fcmp_lane(c, 2, x & 0x7fff, y & 0x7fff) ? 0xffff : 0; break;        /* FACGT */
        default: return 0;
        }
    }
    wr_v(c, rd, r, lanes);
    return 1;
}

static uint16_t sat16(float x, unsigned rm, int is_unsigned)
{
    if (x != x) return 0;
    int64_t v = (int64_t)to_int(x < -1e9f ? -1e9f : x > 1e9f ? 1e9f : x, rm, 0, 1);
    if (is_unsigned) return v < 0 ? 0 : v > 0xffff ? 0xffff : (uint16_t)v;
    return (uint16_t)(v < -32768 ? -32768 : v > 32767 ? 32767 : v);
}

/* 双寄存器杂项：U:a:opcode(5) */
static int vec_misc(uint8_t *c, uint32_t w)
{
    unsigned rd = w & 31, rn = w >> 5 & 31;
    unsigned lanes = (w >> 30 & 1) ? 8 : 4, op = (w >> 29 & 1) << 6 | (w >> 23 & 1) << 5 | (w >> 12 & 31);
    uint16_t r[8];
    for (unsigned i = 0; i < lanes; i++) {
        uint16_t a = lane(c, rn, i);
        float x = h2f(a);
        switch (op) {
        case 0x2c: r[i] = fcmp_lane(c, 2, a, 0) ? 0xffff : 0; break;                  /* FCMGT #0 */
        case 0x2d: r[i] = fcmp_lane(c, 0, a, 0) ? 0xffff : 0; break;                  /* FCMEQ #0 */
        case 0x2e: r[i] = fcmp_lane(c, 2, 0, a) ? 0xffff : 0; break;                  /* FCMLT #0 */
        case 0x6c: r[i] = fcmp_lane(c, 1, a, 0) ? 0xffff : 0; break;                  /* FCMGE #0 */
        case 0x6d: r[i] = fcmp_lane(c, 1, 0, a) ? 0xffff : 0; break;                  /* FCMLE #0 */
        case 0x2f: r[i] = a & 0x7fff; break;                                      /* FABS */
        case 0x6f: r[i] = a ^ 0x8000; break;                                      /* FNEG */
        case 0x7f: r[i] = hnan(a) ? nan_result(c, a, a, 0) : f2h(__builtin_sqrtf(x)); break;      /* FSQRT */
        case 0x3d: r[i] = hnan(a) ? nan_result(c, a, a, 0) : f2h(1.0f / x); break;                /* FRECPE */
        case 0x7d: r[i] = hnan(a) ? nan_result(c, a, a, 0) : f2h(1.0f / __builtin_sqrtf(x)); break;   /* FRSQRTE */
        case 0x18: case 0x19: case 0x38: case 0x39: case 0x58: case 0x59: case 0x79: {             /* FRINT N M P Z A X I */
            static const unsigned char mode[] = {[0x18] = 0, [0x19] = 2, [0x38] = 1, [0x39] = 3, [0x58] = 4, [0x59] = 5, [0x79] = 6};
            r[i] = hnan(a) ? nan_result(c, a, a, 0) : round_int(mode[op], x);
            break;
        }
        case 0x1a: case 0x1b: case 0x1c: case 0x3a: case 0x3b:                     /* FCVT N M A P Z S */
        case 0x5a: case 0x5b: case 0x5c: case 0x7a: case 0x7b: {                   /* FCVT N M A P Z U */
            static const unsigned char mode[] = {[0x1a] = 0, [0x1b] = 2, [0x1c] = 4, [0x3a] = 1, [0x3b] = 3};
            r[i] = sat16(x, mode[op & 0x3f], op >> 6);
            break;
        }
        case 0x1d: { int16_t s; __builtin_memcpy(&s, &a, 2); r[i] = f2h((float)s); break; }   /* SCVTF */
        case 0x5d: r[i] = f2h((float)a); break;                                                /* UCVTF */
        default: return 0;
        }
    }
    wr_v(c, rd, r, lanes);
    return 1;
}

/* 按元素（FEAT_FP16）：FMLA/FMLS/FMUL/FMULX Vd.4h/8h, Vn, Vm.h[i] 与标量 Hd, Hn, Vm.h[i]。
 * size=00 时只有这几个 FP16 opcode 有定义；Rm 只有 4 位（M 是下标位），下标 H:L:M。 */
static int fp16_elem(uint8_t *c, uint32_t w)
{
    unsigned rd = w & 31, rn = w >> 5 & 31, rm = w >> 16 & 15;
    unsigned idx = (w >> 11 & 1) << 2 | (w >> 21 & 1) << 1 | (w >> 20 & 1);
    unsigned scalar = w >> 28 & 1, lanes = scalar ? 1 : (w >> 30 & 1) ? 8 : 4;
    unsigned op = (w >> 29 & 1) << 4 | (w >> 12 & 15);
    uint16_t y = lane(c, rm, idx), r[8];
    float fy = h2f(y);
    for (unsigned i = 0; i < lanes; i++) {
        uint16_t x = lane(c, rn, i);
        int nan = hnan(x) || hnan(y);
        switch (op) {
        case 0x01: case 0x05: {                                          /* FMLA / FMLS */
            uint16_t acc = lane(c, rd, i), m = op == 0x05 ? x ^ 0x8000 : x;
            if (!fma_nan(c, acc, m, y, &r[i]))
                r[i] = d2h((double)h2f(acc) + (double)h2f(m) * (double)fy);
            break;
        }
        case 0x09: r[i] = nan ? nan_result(c, x, y, 1) : f2h(h2f(x) * fy); break;        /* FMUL */
        case 0x19: {                                                                     /* FMULX */
            int zi = (!(x & 0x7fff) && (y & 0x7fff) == 0x7c00) || ((x & 0x7fff) == 0x7c00 && !(y & 0x7fff));
            r[i] = nan ? nan_result(c, x, y, 1) : zi ? (0x4000 | ((x ^ y) & 0x8000)) : f2h(h2f(x) * fy);
            break;
        }
        default: return 0;
        }
    }
    if (scalar) wr_h(c, rd, r[0]);
    else wr_v(c, rd, r, lanes);
    return 1;
}

/* FEAT_RDM（ARMv8.1，A8X 没有）：SQRDMLAH/SQRDMLSH，向量/标量、同型/按元素，16/32 位元素。
 * 结果 = 饱和((a << es) ± 2·n·m + 2^(es-1)) >> es，饱和时置 FPSR.QC。 */
static int rdm(uint8_t *c, uint32_t w, int elem)
{
    unsigned rd = w & 31, rn = w >> 5 & 31, size = w >> 22 & 3;
    unsigned scalar = w >> 28 & 1, sub = elem ? w >> 13 & 1 : w >> 11 & 1;
    if (size != 1 && size != 2)
        return 0;
    unsigned es = size == 1 ? 16 : 32, lanes = scalar ? 1 : ((w >> 30 & 1) ? 128 : 64) / es;
    unsigned rm = w >> 16 & 31, idx = 0;
    if (elem) {
        if (size == 1) { idx = (w >> 11 & 1) << 2 | (w >> 21 & 1) << 1 | (w >> 20 & 1); rm &= 15; }
        else idx = (w >> 11 & 1) << 1 | (w >> 21 & 1);
    }
    uint8_t *qn = (uint8_t *)Q(c, rn), *qm = (uint8_t *)Q(c, rm), *qd = (uint8_t *)Q(c, rd);
    int64_t lim = ((int64_t)1 << (es - 1)) - 1;
    uint32_t out[4] = {0};
    int qc = 0;
    for (unsigned i = 0; i < lanes; i++) {
        unsigned j = elem ? idx : i;
        int64_t a, n, m;
        if (es == 16) { a = ((int16_t *)qd)[i]; n = ((int16_t *)qn)[i]; m = ((int16_t *)qm)[j]; }
        else { a = ((int32_t *)qd)[i]; n = ((int32_t *)qn)[i]; m = ((int32_t *)qm)[j]; }
        __int128 p = (__int128)(n * m) * 2;
        __int128 acc = ((__int128)a << es) + (sub ? -p : p) + ((__int128)1 << (es - 1));
        int64_t v = (int64_t)(acc >> es);
        if (v > lim) { v = lim; qc = 1; }
        else if (v < -lim - 1) { v = -lim - 1; qc = 1; }
        if (es == 16) ((uint16_t *)out)[i] = (uint16_t)v;
        else out[i] = (uint32_t)v;
    }
    Q(c, rd)[0] = (uint64_t)out[1] << 32 | out[0];
    Q(c, rd)[1] = (uint64_t)out[3] << 32 | out[2];
    if (qc) FPSR(c) |= 1u << 27;
    return 1;
}

static int emulate(uint8_t *c, uint32_t w)
{
    unsigned rd = w & 31, rn = w >> 5 & 31, rm = w >> 16 & 31;

    if ((w & 0xfffffc00) == 0x1e7e0000) {               /* FJCVTZS Wd, Dn（FEAT_JSCVT；arm64e 的 JSC JIT 无条件使用） */
        /* 双精度按 JavaScript 的 ToInt32 截断：向零取整、模 2^32。Z=1 当且仅当结果精确（无舍入、不溢出、不是 -0.0）；
         * NaN/无穷 结果 0 并报 InvalidOp，溢出报 InvalidOp，不精确报 Inexact；NZCV = 0:Z:00。FZ 下次正规数当 0 并报 IDC。 */
        uint64_t b = Q(c, rn)[0], sig = b & 0xfffffffffffffull, mag = 0;
        unsigned e = b >> 52 & 0x7ff, sign = b >> 63, fl = 0;
        int z = 1;
        if (e == 0x7ff) {
            fl = 1;
            z = 0;
        } else {
            if (e == 0 && sig && (FPCR(c) & (1u << 24))) {
                sig = 0;
                fl = 0x80;
            }
            if (e == 0) {
                if (sig) { z = 0; fl |= 0x10; }
                else if (sign) z = 0;
            } else {
                int ovf = 0;
                sig |= 1ull << 52;
                if (e < 1023) {
                    z = 0;
                    fl |= 0x10;
                } else if (e < 1075) {
                    unsigned sh = 1075 - e;
                    mag = sig >> sh;
                    if (sig & ((1ull << sh) - 1)) { z = 0; fl |= 0x10; }
                    ovf = sign ? mag > 0x80000000ull : mag > 0x7fffffffull;
                } else {
                    unsigned sh = e - 1075;
                    mag = sh < 64 ? sig << sh : 0;
                    ovf = 1;
                }
                if (ovf) {
                    z = 0;
                    fl = (fl & ~0x10u) | 1;
                }
            }
        }
        wr_x(c, rd, sign ? (uint32_t)(0 - (uint32_t)mag) : (uint32_t)mag, 0);
        CPSR(c) = (CPSR(c) & 0x0fffffff) | (uint32_t)z << 30;
        FPSR(c) |= fl;
        return 1;
    }

    if ((w & 0x9fc00400) == 0x0f000000 || (w & 0xdfc00400) == 0x5f000000)   /* 按元素 .h（向量/标量） */
        return fp16_elem(c, w);
    if ((w & 0xbf20f400) == 0x2e008400 || (w & 0xff20f400) == 0x7e008400)   /* SQRDMLAH/SQRDMLSH 同型 */
        return rdm(c, w, 0);
    if ((w & 0xbf00d400) == 0x2f00d000 || (w & 0xff00d400) == 0x7f00d000)   /* SQRDMLAH/SQRDMLSH 按元素 */
        return rdm(c, w, 1);

    if ((w & 0x9f60c400) == 0x0e400400)                 /* 向量三操作数 .4h/.8h */
        return vec_three(c, w);
    if ((w & 0x9f7e0c00) == 0x0e780800)                 /* 向量双寄存器杂项 .4h/.8h */
        return vec_misc(c, w);
    if ((w & 0xbff8fc00) == 0x0f00fc00) {               /* FMOV Vd.4h/.8h, #imm */
        unsigned imm = (w >> 11 & 0xe0) | (w >> 5 & 0x1f);
        uint16_t b = (imm & 0x80) << 8 | ((imm & 0x40) ? 0x3000 : 0x4000) | (imm & 0x3f) << 6, r[8];
        for (unsigned i = 0; i < 8; i++) r[i] = b;
        wr_v(c, rd, r, (w >> 30 & 1) ? 8 : 4);
        return 1;
    }

    if ((w & 0xffc00000) == 0x1fc00000) {               /* FMADD/FMSUB/FNMADD/FNMSUB Hd, Hn, Hm, Ha */
        unsigned ra = w >> 10 & 31, o1 = w >> 21 & 1, o0 = w >> 15 & 1;
        /* 先取反再做 NaN 处理（Arm 伪代码：FNMADD/FNMSUB 取反 addend，FMSUB/FNMADD 取反 op1） */
        uint16_t acc = rd_h(c, ra) ^ (o1 ? 0x8000 : 0), a = rd_h(c, rn) ^ ((o1 ^ o0) ? 0x8000 : 0), b = rd_h(c, rm), n;
        if (fma_nan(c, acc, a, b, &n)) {
            wr_h(c, rd, n);
            return 1;
        }
        wr_h(c, rd, d2h((double)h2f(acc) + (double)h2f(a) * (double)h2f(b)));
        return 1;
    }
    if ((w & 0xffe01fe0) == 0x1ee01000) {               /* FMOV Hd, #imm */
        unsigned imm = w >> 13 & 0xff;
        uint16_t b = (imm & 0x80) << 8 | ((imm & 0x40) ? 0x3000 : 0x4000) | (imm & 0x3f) << 6;
        wr_h(c, rd, b);
        return 1;
    }
    if ((w & 0xffe07c00) == 0x1ee04000) {               /* 1 源 */
        unsigned op = w >> 15 & 0x3f;
        uint16_t a = rd_h(c, rn);
        switch (op) {
        case 0: wr_h(c, rd, a); return 1;                       /* FMOV */
        case 1: wr_h(c, rd, a & 0x7fff); return 1;              /* FABS */
        case 2: wr_h(c, rd, a ^ 0x8000); return 1;              /* FNEG */
        case 3:                                                 /* FSQRT */
            wr_h(c, rd, hnan(a) ? nan_result(c, a, a, 0) : f2h(__builtin_sqrtf(h2f(a))));
            return 1;
        case 8: case 9: case 10: case 11: case 12: case 14: case 15: {   /* FRINT N P M Z A X I */
            if (hnan(a)) { wr_h(c, rd, nan_result(c, a, a, 0)); return 1; }
            unsigned rmode = op == 14 ? 5 : op == 15 ? 6 : op - 8;     /* 5 FRINTX，6 FRINTI */
            wr_h(c, rd, round_int(rmode, h2f(a)));
            return 1;
        }
        }
        return 0;
    }
    if ((w & 0xffe00c00) == 0x1ee00800) {               /* 2 源 */
        unsigned op = w >> 12 & 15;
        uint16_t a = rd_h(c, rn), b = rd_h(c, rm);
        if (op >= 4 && op <= 7) { wr_h(c, rd, minmax(c, op, a, b)); return 1; }
        if (op > 8) return 0;
        uint16_t neg = op == 8 ? 0x8000 : 0;                    /* FNMUL = FPNeg(FPMul)：先舍入再取反，NaN 也取反 */
        if (hnan(a) || hnan(b)) { wr_h(c, rd, nan_result(c, a, b, 1) ^ neg); return 1; }
        float x = h2f(a), y = h2f(b), r;
        switch (op) {
        case 1: r = x / y; break;
        case 2: r = x + y; break;
        case 3: r = x - y; break;
        default: r = x * y; break;                              /* FMUL / FNMUL */
        }
        wr_h(c, rd, f2h(r) ^ neg);
        return 1;
    }
    if ((w & 0xffe0fc07) == 0x1ee02000) {               /* FCMP/FCMPE Hn, Hm|#0 */
        uint16_t b = (w & 8) ? 0 : rd_h(c, rm);
        CPSR(c) = (CPSR(c) & 0x0fffffff) | fcmp_flags(c, rd_h(c, rn), b, w >> 4 & 1);     /* bit 4：FCMPE */
        return 1;
    }
    if ((w & 0xffe00c00) == 0x1ee00400) {               /* FCCMP/FCCMPE */
        uint32_t f = cond_holds(CPSR(c), w >> 12 & 15) ? fcmp_flags(c, rd_h(c, rn), rd_h(c, rm), w >> 4 & 1)
                                                        : (w & 15) << 28;     /* bit 4：FCCMPE */
        CPSR(c) = (CPSR(c) & 0x0fffffff) | f;
        return 1;
    }
    if ((w & 0xffe00c00) == 0x1ee00c00) {               /* FCSEL */
        wr_h(c, rd, cond_holds(CPSR(c), w >> 12 & 15) ? rd_h(c, rn) : rd_h(c, rm));
        return 1;
    }
    if ((w & 0x7fe0fc00) == 0x1ee00000) {               /* 整数 <-> 半精度 */
        int sf = w >> 31;
        unsigned rmode = w >> 19 & 3, op = w >> 16 & 7;
        if (rmode == 0 && op == 6) { wr_x(c, rd, rd_h(c, rn), sf); return 1; }          /* FMOV Rd, Hn */
        if (rmode == 0 && op == 7) { wr_h(c, rd, (uint16_t)rd_x(c, rn)); return 1; }    /* FMOV Hd, Rn */
        if (rmode == 0 && (op == 2 || op == 3)) {                                       /* SCVTF/UCVTF */
            uint64_t v = rd_x(c, rn);
            double d;
            if (op == 2) d = sf ? (double)(int64_t)v : (double)(int32_t)v;
            else d = sf ? (double)v : (double)(uint32_t)v;
            wr_h(c, rd, d2h(d));
            return 1;
        }
        if (op <= 1 || op == 4 || op == 5) {                                            /* FCVT[NPMZA][SU] */
            if ((op >= 4) && rmode) return 0;
            unsigned rm2 = op >= 4 ? 4 : rmode == 0 ? 0 : rmode;
            wr_x(c, rd, to_int(h2f(rd_h(c, rn)), rm2, op & 1, sf), sf);
            return 1;
        }
        return 0;
    }
    if ((w & 0x7fe00000) == 0x1ec00000) {               /* 定点：SCVTF/UCVTF/FCVTZS/FCVTZU，fbits = 64 - scale */
        int sf = w >> 31;
        unsigned rmode = w >> 19 & 3, op = w >> 16 & 7, fbits = 64 - (w >> 10 & 63);
        if (!sf && fbits > 32)                          /* 32 位形式 scale<32 未分配 */
            return 0;
        double scale = (double)(1ull << fbits / 2) * (double)(1ull << (fbits - fbits / 2));
        if (rmode == 0 && (op == 2 || op == 3)) {
            uint64_t v = rd_x(c, rn);
            double d = op == 2 ? (sf ? (double)(int64_t)v : (double)(int32_t)v) : (sf ? (double)v : (double)(uint32_t)v);
            wr_h(c, rd, d2h(d / scale));
            return 1;
        }
        if (rmode == 3 && op <= 1) {
            wr_x(c, rd, to_int((float)((double)h2f(rd_h(c, rn)) * scale), 3, op, sf), sf);
            return 1;
        }
        return 0;
    }
    return 0;
}

/* CRC32{B,H,W,X} / CRC32C{B,H,W,X}（FEAT_CRC32，A8/A8X 没有）：第三方 macOS 程序（Firefox 等）按 apple-m1
 * 编译会直接用。按位反射计算，不取反（与指令语义一致）；X 形式要求 sf=1，其余 sf=0，否则不认。
 * 已在 Apple 芯片上与硬件指令逐一对比。 */
static int crc32(uint8_t *c, uint32_t insn)
{
    unsigned d = insn & 31, n = insn >> 5 & 31, m = insn >> 16 & 31;
    unsigned sz = insn >> 10 & 3, cc = insn >> 12 & 1, sf = insn >> 31;
    if ((sz == 3) != sf)
        return 0;
    uint32_t poly = cc ? 0x82f63b78u : 0xedb88320u;
    uint32_t crc = (uint32_t)rd_x(c, n);
    uint64_t data = rd_x(c, m);
    unsigned bits = 8u << sz;
    for (unsigned i = 0; i < bits; i++) {
        uint32_t b = (crc ^ (uint32_t)(data >> i)) & 1;
        crc = (crc >> 1) ^ (poly & (0u - b));
    }
    wr_x(c, d, crc, 0);
    return 1;
}

/* FEAT_SHA3（EOR3、BCAX、RAX1、XAR，A8/A8X 没有）：NSS 的 Keccak 按 apple-m1 编译会直接用（Firefox 网络线程）。
 * 只动 128 位向量寄存器，已在 Apple 芯片上与硬件指令逐一对比。 */
static inline uint64_t rol64(uint64_t x, unsigned r) { r &= 63; return r ? x << r | x >> (64 - r) : x; }

static int sha3(uint8_t *c, uint32_t insn)
{
    unsigned d = insn & 31, n = insn >> 5 & 31, m = insn >> 16 & 31, a = insn >> 10 & 31;
    uint64_t r[2];
    if ((insn & 0xffe08000u) == 0xce000000u) {          /* EOR3 */
        for (int i = 0; i < 2; i++) r[i] = Q(c, n)[i] ^ Q(c, m)[i] ^ Q(c, a)[i];
    } else if ((insn & 0xffe08000u) == 0xce200000u) {   /* BCAX */
        for (int i = 0; i < 2; i++) r[i] = Q(c, n)[i] ^ (Q(c, m)[i] & ~Q(c, a)[i]);
    } else if ((insn & 0xffe0fc00u) == 0xce608c00u) {   /* RAX1 */
        for (int i = 0; i < 2; i++) r[i] = Q(c, n)[i] ^ rol64(Q(c, m)[i], 1);
    } else if ((insn & 0xffe00000u) == 0xce800000u) {   /* XAR #imm6 = ROR */
        unsigned imm = insn >> 10 & 63;
        for (int i = 0; i < 2; i++) r[i] = rol64(Q(c, n)[i] ^ Q(c, m)[i], 64 - imm);
    } else {
        return 0;
    }
    Q(c, d)[0] = r[0];
    Q(c, d)[1] = r[1];
    return 1;
}

/* FEAT_DotProd（SDOT/UDOT，向量与按元素形式，A8/A8X 没有）：Firefox 的编解码库（dav1d/libvpx）与 onnxruntime 有。
 * 每个 32 位通道累加 4 个字节乘积；Q=0 时只算低 64 位并清高 64 位。已在 Apple 芯片上与硬件指令逐一对比。 */
static int dotprod(uint8_t *c, uint32_t insn)
{
    unsigned d = insn & 31, n = insn >> 5 & 31, q = insn >> 30 & 1, u = insn >> 29 & 1, m, idx = 0;
    int byelem = (insn & 0x9fc0f400u) == 0x0f80e000u;
    if (byelem) {
        m = insn >> 16 & 31;                            /* M:Rm */
        idx = (insn >> 11 & 1) << 1 | (insn >> 21 & 1); /* H:L */
    } else if ((insn & 0x9fe0fc00u) == 0x0e809400u) {
        m = insn >> 16 & 31;
    } else {
        return 0;
    }
    uint8_t vn[16], vm[16];
    uint32_t vd[4];
    __builtin_memcpy(vn, Q(c, n), 16);
    __builtin_memcpy(vm, Q(c, m), 16);
    __builtin_memcpy(vd, Q(c, d), 16);
    unsigned lanes = q ? 4 : 2;
    for (unsigned e = 0; e < lanes; e++) {
        int32_t acc = (int32_t)vd[e];
        for (unsigned k = 0; k < 4; k++) {
            uint8_t a = vn[4 * e + k], b = vm[4 * (byelem ? idx : e) + k];
            acc += u ? (int32_t)a * (int32_t)b : (int32_t)(int8_t)a * (int32_t)(int8_t)b;
        }
        vd[e] = (uint32_t)acc;
    }
    if (!q)
        vd[2] = vd[3] = 0;
    __builtin_memcpy(Q(c, d), vd, 16);
    return 1;
}

int refract_fp16(uint8_t *ctx, uint32_t insn)
{
    if (*(uint32_t *)ctx != FLAVOR64)
        return 0;
    if (((insn & 0x9fe0fc00u) == 0x0e809400u || (insn & 0x9fc0f400u) == 0x0f80e000u) && dotprod(ctx, insn))
        return 1;
    if ((insn & 0x7fe0e000u) == 0x1ac04000u)
        return crc32(ctx, insn);
    if ((insn & 0xff000000u) == 0xce000000u && sha3(ctx, insn))
        return 1;
    uint64_t fpcr = FPCR(ctx) & 0x03c00000;            /* DN FZ RMode；AHP 不透传：FEAT_FP16 运算总按 IEEE 半精度，AHP 只管 FCVT */
    __asm__ volatile("msr fpcr, %0\n msr fpsr, xzr" :: "r"(fpcr));
    int done = emulate(ctx, insn);
    uint64_t fpsr;
    __asm__ volatile("mrs %0, fpsr\n msr fpcr, xzr" : "=r"(fpsr));
    if (done)
        FPSR(ctx) |= (uint32_t)fpsr & 0x9f;
    return done;
}
