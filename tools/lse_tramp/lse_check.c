// lse_tramp 跳板（LSE/CAS/CASP）验证。build/lse_tramp/lse.S、lse.h 由 gen.py 生成。
//   lse_check equal N  ：每种形状 N 组随机输入，对照原指令与跳板：x0..x30（x18 与证明已死的临时寄存器除外）、sp、NZCV、32 字节内存。
//   lse_check conc F I ：F 个线程各 I 次，一半原指令、一半跳板，操作同一内存（计数器、CAS +1、加锁/解锁、CASP 双计数）。
//   lse_check time N   ：每次操作的耗时（扣掉框架开销），无竞争路径。
// Apple Silicon Mac 上"原指令"是真指令；A8X 上是内核模拟（kc.macos_lse_emul）。
// 编译：clang -arch arm64 -mcpu=apple-a8 -O2 -I build/lse_tramp tools/lse_tramp/lse_check.c build/lse_tramp/lse.S -o build/lse_tramp/lse_check
//   （-mcpu=apple-a8：测试框架自己的原子操作（期望值、加锁）按 ARMv8.0 生成，在 A8X 上不陷入内核模拟、不混进测量）
// 环境变量：CHECK_MODE（conc：0 一半一半，1 全原指令，2 全跳板）、CHECK_SITE / CHECK_FROM / CHECK_TO（只跑部分形状）、
//           CHECK_NO_FENCE（见 conc 里"无序指令"的说明）。
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <pthread.h>
#include <mach/mach_time.h>
#include "lse.h"

typedef struct { uint64_t r[31], sp, nzcv; } st;
_Static_assert(sizeof(st) == 264, "state");
__attribute__((noinline)) static void call(fn f, st *s) { f(s); __asm__ volatile("" ::: "memory"); }

static uint64_t z = 0x9E3779B97F4A7C15ull;
static uint64_t rnd(void) { uint64_t x = (z += 0x9E3779B97F4A7C15ull); x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9ull; x = (x ^ (x >> 27)) * 0x94D049BB133111EBull; return x ^ (x >> 31); }
static uint64_t val(void) {                     // 偏向边界值：0..3、全 1、高半有值、2^31 附近、32 位、最高位
  uint64_t v = rnd();
  switch (rnd() % 7) {
    case 0: return v & 3; case 1: return ~0ull; case 2: return (v & 0xffffffff00000000ull) | (rnd() & 1);
    case 3: return 0x7fffffffull + (v & 1); case 4: return v & 0xffffffffull; case 5: return 0x8000000000000000ull | (v & 1);
    default: return v;
  }
}
static uint64_t rr(const st *s, int i) { return i == 31 ? 0 : s->r[i]; }
static int pick(int k) {
  if (getenv("CHECK_SITE") && atoi(getenv("CHECK_SITE")) != k) return 0;
  if (getenv("CHECK_FROM") && k < atoi(getenv("CHECK_FROM"))) return 0;
  if (getenv("CHECK_TO") && k > atoi(getenv("CHECK_TO"))) return 0;
  return 1;
}

static int equal(long N) {
  int bad_sites = 0; long covered = 0;
  for (int k = 0; k < NSITES; k++) {
    if (!pick(k)) continue;
    const site *S = &SITES[k];
    long diff = 0, stores = 0;
    for (long it = 0; it < N; it++) {
      _Alignas(16) uint8_t mem[32], init[32], after[2][32];
      st e, o[2];
      for (int i = 0; i < 32; i++) init[i] = (uint8_t)rnd();
      for (int i = 0; i < 31; i++) e.r[i] = val();
      e.sp = 0; e.nzcv = (rnd() & 15) << 28;
      int off = S->kind == 3 ? (S->sf ? 16 : 8 * (1 + (rnd() & 1))) : S->sf ? 8 : ((rnd() & 1) ? 8 : 12);
      e.r[S->n] = (uint64_t)(mem + off);
      if (S->kind == 3 && (rnd() & 1)) {                     // casp：一半情况内存里放期望值（走"相等"路径）
        uint64_t a0 = rr(&e, S->s), a1 = rr(&e, S->s + 1);
        if (S->sf) { memcpy(init + off, &a0, 8); memcpy(init + off + 8, &a1, 8); }
        else { uint32_t b0 = (uint32_t)a0, b1 = (uint32_t)a1; memcpy(init + off, &b0, 4); memcpy(init + off + 4, &b1, 4); }
      }
      if (S->kind == 0 && (rnd() & 1)) {                     // cas：同上
        uint64_t x = rr(&e, S->s);
        if (S->sf) memcpy(init + off, &x, 8); else { uint32_t y = (uint32_t)x; memcpy(init + off, &y, 4); }
      }
      fn F[2] = {S->nat, S->det};
      for (int v = 0; v < 2; v++) { memcpy(mem, init, 32); o[v] = e; call(F[v], &o[v]); memcpy(after[v], mem, 32); }
      if (memcmp(after[0], init, 32)) stores++;
      int bad = memcmp(after[0], after[1], 32) || o[0].sp != o[1].sp || (o[0].nzcv & 0xf0000000) != (o[1].nzcv & 0xf0000000);
      for (int i = 0; i < 31; i++) if (i != 18 && !(S->dead >> i & 1) && o[0].r[i] != o[1].r[i]) bad = 1;
      if (bad) {
        if (diff < 3) {
          printf("  不同 %s：\n", S->name);
          for (int i = 0; i < 31; i++) if (o[0].r[i] != o[1].r[i]) printf("    x%d 原指令 %016llx 跳板 %016llx（之前 %016llx）\n", i, (unsigned long long)o[0].r[i], (unsigned long long)o[1].r[i], (unsigned long long)e.r[i]);
          printf("    nzcv %llx/%llx 内存不同 %d\n", (unsigned long long)o[0].nzcv, (unsigned long long)o[1].nzcv, memcmp(after[0], after[1], 32));
        }
        diff++;
      }
    }
    if (diff) printf("%4d %-60s %ld 组输入，%ld 次写入，%ld 处不同\n", k, S->name, N, stores, diff);
    bad_sites += diff != 0; covered += S->count;
  }
  printf("EQUAL：%d 种形状不一致（共 %d 种，覆盖缓存里 %ld 处）\n", bad_sites, NSITES, covered);
  return bad_sites;
}

// ---------------------------------------------------------------- 并发
typedef struct { const site *S; int id, native; long iters; uint64_t *cell; volatile uint64_t *guarded; uint32_t *seen; long nseen; long retries; } arg;
static void prep(st *s) { for (int i = 0; i < 31; i++) s->r[i] = rnd() | 0x1000; s->nzcv = 0; s->sp = 0; }
static uint64_t G(const site *S, uint64_t g) { return S->sz == 3 ? 0 : g & ~((1ull << (8 << S->sz)) - 1); }   // 窄操作时寄存器高位放垃圾
static uint64_t M(const site *S, uint64_t v) { return S->sz == 3 ? v : v & ((1ull << (8 << S->sz)) - 1); }   // 宽度 0 b、1 h、2 w、3 x
// 每种形状能做的并发场景：1 ldadd 计数，2 CAS +1，3 跳板加锁，4 跳板解锁，5 CASP 双计数，
// 6 位操作（ldset/ldclr/ldeor：每个线程只动自己那一位，同一个字里有别的线程的位，丢一次更新就会弄错别人的位）；
// 0 = 寄存器与地址或彼此重合，没法构造（这些形状只由 equal 覆盖）。
static int scenario(const site *S) {
  int s = S->s, t = S->t, n = S->n;
  if (S->kind == 3) {
    int r[5] = {s, s + 1, t, t + 1, n};
    for (int i = 0; i < 5; i++) for (int j = i + 1; j < 5; j++) if (r[i] == r[j]) return 0;
    return 5;
  }
  if (S->kind >= 4) return s != n && s != 31 ? 6 : 0;               // t == n 可以：每次调用都重新装地址，旧值从 t 读
  if (S->kind == 2) return s != n && s != 31 ? 1 : 0;
  if (S->kind == 1) return s == 31 || (s != n && s != t) ? 4 : 0;          // swp：写 0 解锁（wzr 或 Rs = 0）
  if (s == 31 || s == n || t == n || (s == t && t != 31)) return 0;        // cas：需要能单独设置"期望值"寄存器
  if (t == 31) return 4;                                                   // cas -> 0：解锁
  return S->acq ? 3 : 2;
}
static uint64_t aop(const site *S, uint64_t *p, int op, uint64_t v) {   // C 侧的原子位操作：0 or，1 and-not，2 xor；返回旧值
  switch (S->sz) {
    case 3: return op == 0 ? __atomic_fetch_or(p, v, __ATOMIC_ACQ_REL) : op == 1 ? __atomic_fetch_and(p, ~v, __ATOMIC_ACQ_REL) : __atomic_fetch_xor(p, v, __ATOMIC_ACQ_REL);
    case 2: { uint32_t *q = (uint32_t *)p, w = (uint32_t)v; return op == 0 ? __atomic_fetch_or(q, w, __ATOMIC_ACQ_REL) : op == 1 ? __atomic_fetch_and(q, ~w, __ATOMIC_ACQ_REL) : __atomic_fetch_xor(q, w, __ATOMIC_ACQ_REL); }
    case 1: { uint16_t *q = (uint16_t *)p, w = (uint16_t)v; return op == 0 ? __atomic_fetch_or(q, w, __ATOMIC_ACQ_REL) : op == 1 ? __atomic_fetch_and(q, (uint16_t)~w, __ATOMIC_ACQ_REL) : __atomic_fetch_xor(q, w, __ATOMIC_ACQ_REL); }
    default: { uint8_t *q = (uint8_t *)p, w = (uint8_t)v; return op == 0 ? __atomic_fetch_or(q, w, __ATOMIC_ACQ_REL) : op == 1 ? __atomic_fetch_and(q, (uint8_t)~w, __ATOMIC_ACQ_REL) : __atomic_fetch_xor(q, w, __ATOMIC_ACQ_REL); }
  }
}
static void *worker(void *p) {
  arg *a = p; const site *S = a->S; fn f = a->native ? S->nat : S->det; st s, e; prep(&e);
  uint64_t tok = a->id + 1;
  int sc = scenario(S);
  for (long i = 0; i < a->iters; i++) {
    if (sc == 5) {                                             // casp 两半同时 +1：撕裂 = 两半不等
      for (;;) {
        uint64_t lo, hi;
        if (S->sf) { lo = __atomic_load_n(&a->cell[0], __ATOMIC_RELAXED); hi = __atomic_load_n(&a->cell[1], __ATOMIC_RELAXED); }
        else { lo = __atomic_load_n((uint32_t *)a->cell, __ATOMIC_RELAXED); hi = __atomic_load_n((uint32_t *)a->cell + 1, __ATOMIC_RELAXED); }
        s = e; s.r[S->s] = lo | G(S, 0x5a5a5a5a00000000ull); s.r[S->s + 1] = hi | G(S, 0x5a5a5a5a00000000ull);
        s.r[S->t] = M(S, lo + 1); s.r[S->t + 1] = M(S, hi + 1); s.r[S->n] = (uint64_t)a->cell; call(f, &s);
        if (M(S, s.r[S->s]) == lo && M(S, s.r[S->s + 1]) == hi) { a->nseen++; break; }
        a->retries++;
      }
      continue;
    }
    if (sc == 6) {                                             // 位操作：本线程的位，旧值必须符合预期
      uint64_t bit = 1ull << (a->id % (8 << S->sz)), old;
      #define RUN(v) (s = e, s.r[S->s] = (v) | G(S, 0x6c6c6c6c6c6c6c00ull), s.r[S->n] = (uint64_t)a->cell, call(f, &s), M(S, S->t == 31 ? bit * want : s.r[S->t]))
      int want;
      // 除了检查旧值，还要确认这次操作真的写进去了（STXR 失败不重试的跳板，旧值看起来也对）
      if (S->kind == 6) { want = 0; old = RUN(bit); if (((old & bit) != 0) != want) a->retries = -1000000; if (!(aop(S, a->cell, 1, bit) & bit)) a->retries = -1000000; }
      else if (S->kind == 4) { if (aop(S, a->cell, 0, bit) & bit) a->retries = -1000000; want = 1; old = RUN(bit); if (((old & bit) != 0) != want) a->retries = -1000000; }
      else { want = 0; old = RUN(bit); if (((old & bit) != 0) != want) a->retries = -1000000; want = 1; old = RUN(bit); if (((old & bit) != 0) != want) a->retries = -1000000; }
      #undef RUN
      a->nseen++;
      continue;
    }
    if (sc == 1) {                                             // ldadd +1：每个旧值只能出现一次
      s = e; s.r[S->s] = 1 | G(S, 0xabcdabcdabcdab00ull); s.r[S->n] = (uint64_t)a->cell; call(f, &s);
      a->seen[a->nseen++] = (uint32_t)M(S, S->t == 31 ? 0 : s.r[S->t]);
    } else if (sc == 2) {                                      // CAS +1
      for (;;) {
        uint64_t v = M(S, __atomic_load_n(a->cell, __ATOMIC_RELAXED));
        s = e; s.r[S->s] = v | G(S, 0x5a5a5a5a5a5a5a5aull); s.r[S->t] = M(S, v + 1) | G(S, 0xa5a5a5a5a5a5a5a5ull);
        s.r[S->n] = (uint64_t)a->cell; call(f, &s);
        if (M(S, s.r[S->s]) == v) { a->seen[a->nseen++] = (uint32_t)v; break; }
        a->retries++;
      }
    } else if (sc == 3) {                                      // 跳板加锁（0 -> 令牌），C 代码 release 解锁
      for (;;) {
        s = e; s.r[S->s] = G(S, 0x7770777077707770ull); s.r[S->t] = tok; s.r[S->n] = (uint64_t)a->cell; call(f, &s);
        if (M(S, s.r[S->s]) == 0) break;
        a->retries++;
      }
      uint64_t x = *a->guarded; for (volatile int j = 0; j < 3; j++) {} *a->guarded = x + 1;
      switch (S->sz) { case 3: __atomic_store_n(a->cell, 0, __ATOMIC_RELEASE); break; case 2: __atomic_store_n((uint32_t *)a->cell, 0, __ATOMIC_RELEASE); break;
        case 1: __atomic_store_n((uint16_t *)a->cell, 0, __ATOMIC_RELEASE); break; default: __atomic_store_n((uint8_t *)a->cell, 0, __ATOMIC_RELEASE); }
    } else {                                                   // C 代码 acquire 加锁，跳板解锁（cas -> 0 或 swp 0）
      if (S->sz == 3) { uint64_t z0; do z0 = 0; while (!__atomic_compare_exchange_n(a->cell, &z0, tok, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)); }
      else if (S->sz == 2) { uint32_t z0; do z0 = 0; while (!__atomic_compare_exchange_n((uint32_t *)a->cell, &z0, (uint32_t)tok, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)); }
      else if (S->sz == 1) { uint16_t z0; do z0 = 0; while (!__atomic_compare_exchange_n((uint16_t *)a->cell, &z0, (uint16_t)tok, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)); }
      else { uint8_t z0; do z0 = 0; while (!__atomic_compare_exchange_n((uint8_t *)a->cell, &z0, (uint8_t)tok, 1, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)); }
      uint64_t x = *a->guarded; for (volatile int j = 0; j < 3; j++) {} *a->guarded = x + 1;
      // 无序（非 release）指令当解锁用时，真实代码里的顺序由别处的屏障保证；测试里补一个 release 屏障（CHECK_NO_FENCE 去掉）
      if (!S->rel && !getenv("CHECK_NO_FENCE")) __atomic_thread_fence(__ATOMIC_RELEASE);
      s = e; s.r[S->n] = (uint64_t)a->cell;
      if (S->kind == 0) s.r[S->s] = tok | G(S, 0x3333333333333300ull);
      if (S->kind == 1 && S->s != 31) s.r[S->s] = G(S, 0x4444444444444400ull);
      call(f, &s);
      if (S->kind == 0 || S->t != 31) {
        uint64_t old = M(S, S->kind == 0 ? s.r[S->s] : s.r[S->t]);
        if (old != tok) a->retries = -1000000;
      }
    }
  }
  return 0;
}
static int conc(int F, long I) {
  setvbuf(stdout, NULL, _IOLBF, 0);
  int mode = getenv("CHECK_MODE") ? atoi(getenv("CHECK_MODE")) : 0, none = 0, bad = 0, run = 0;
  for (int k = 0; k < NSITES; k++) {
    if (!pick(k)) continue;
    const site *S = &SITES[k];
    if (!scenario(S)) { none++; continue; }
    _Alignas(64) static uint64_t cell[8]; static volatile uint64_t guarded; memset(cell, 0, sizeof cell); guarded = 0;
    pthread_t th[64]; arg A[64]; long total = (long)F * I;
    for (int i = 0; i < F; i++) { A[i] = (arg){S, i, mode == 1 ? 1 : mode == 2 ? 0 : (i & 1), I, cell, &guarded, malloc(I * 4), 0, 0}; pthread_create(&th[i], 0, worker, &A[i]); }
    long retries = 0, nseen = 0; for (int i = 0; i < F; i++) { pthread_join(th[i], 0); retries += A[i].retries; nseen += A[i].nseen; }
    const char *what; int ok;
    if (scenario(S) == 6) {
      what = S->kind == 6 ? "ldset 位" : S->kind == 4 ? "ldclr 位" : "ldeor 位";
      ok = retries >= 0 && M(S, cell[0]) == 0 && nseen == total;
    } else if (scenario(S) == 5) {
      what = "casp 双计数";
      uint64_t lo = S->sf ? cell[0] : ((uint32_t *)cell)[0], hi = S->sf ? cell[1] : ((uint32_t *)cell)[1];
      ok = lo == (uint64_t)total && hi == (uint64_t)total;
    } else if (nseen) {
      what = S->kind == 2 ? "ldadd +1" : "cas +1";
      ok = M(S, cell[0]) == M(S, total);
      if (S->sz >= 2) {                                          // 字节/半字会回绕，只看总数
        uint8_t *b = calloc(total, 1);
        for (int i = 0; i < F; i++) for (long j = 0; j < A[i].nseen; j++) { uint32_t v = A[i].seen[j]; if (v >= total || b[v]++) ok = 0; }
        free(b);
      }
    } else {
      what = scenario(S) == 3 ? "跳板加锁" : "跳板解锁";
      ok = guarded == (uint64_t)total && retries >= 0 && M(S, cell[0]) == 0;
    }
    if (!ok) printf("%4d %-60s %-12s 失败（计数 %llu/%ld，重试 %ld）\n", k, S->name, what, (unsigned long long)(nseen ? M(S, cell[0]) : guarded), total, retries);
    for (int i = 0; i < F; i++) free(A[i].seen);
    bad += !ok; run++;
  }
  printf("CONC：%d 种形状失败（跑了 %d 种，%d 种无法构造场景、只由 equal 覆盖；%d 线程，模式 %d）\n", bad, run, none, F, mode);
  return bad;
}

// ---------------------------------------------------------------- 耗时
static int timing(long N) {
  mach_timebase_info_data_t tb; mach_timebase_info(&tb);
  double sn = 0, sd = 0; int n = 0;
  for (int k = 0; k < NSITES; k++) {
    if (!pick(k)) continue;
    const site *S = &SITES[k]; _Alignas(16) static uint64_t cell[2]; st e, s; prep(&e); e.r[S->n] = (uint64_t)cell;
    if (S->kind == 0) e.r[S->s] = 5;
    if (S->kind == 1 || S->kind == 2) e.r[S->s] = S->s == 31 ? 0 : 1;
    fn F[3] = {S->nop, S->nat, S->det}; double t[3];
    for (int v = 0; v < 3; v++) {
      uint64_t a = mach_absolute_time();
      for (long i = 0; i < N; i++) { cell[0] = 5; s = e; call(F[v], &s); }
      t[v] = (double)(mach_absolute_time() - a) * tb.numer / tb.denom / N;
    }
    sn += t[1] - t[0]; sd += t[2] - t[0]; n++;
  }
  printf("TIME：%d 种形状，每次操作平均 原指令 %.1f ns，跳板 %.1f ns（已扣框架开销）\n", n, sn / n, sd / n);
  return 0;
}

int main(int c, char **v) {
  if (c > 1 && !strcmp(v[1], "equal")) return equal(c > 2 ? atol(v[2]) : 100000) != 0;
  if (c > 1 && !strcmp(v[1], "conc")) return conc(c > 2 ? atoi(v[2]) : 4, c > 3 ? atol(v[3]) : 100000) != 0;
  if (c > 1 && !strcmp(v[1], "time")) return timing(c > 2 ? atol(v[2]) : 200000);
  fprintf(stderr, "用法：lse_check equal N | conc F I | time N\n"); return 2;
}
