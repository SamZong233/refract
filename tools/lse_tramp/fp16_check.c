// lse_tramp 跳板（FCMP(E) Hn、FMOV Hd,#imm）验证。build/lse_tramp/fp16.S、fp16.h 由 gen.py 生成。
//   fp16_check equal N ：每种形状 N 组随机输入（含 ±0、±Inf、NaN、次正规数等），对照原指令与跳板：
//                        x0..x30（x18 与 FMOV 用的已死通用寄存器除外）、sp、NZCV、FPSR、v0..v31 全 128 位。
//   fp16_check time N  ：每次操作的耗时（扣掉框架开销）。
// Mac 上是真 FP16 指令，A8X 上是内核模拟。FPCR = 0（macOS 默认，FZ16 = 0；跳板以此为前提）。
// 编译：clang -arch arm64 -mcpu=apple-a8 -O2 -I build/lse_tramp tools/lse_tramp/fp16_check.c build/lse_tramp/fp16.S -o build/lse_tramp/fp16_check
//   （-mcpu=apple-a8：测试框架自己的原子操作等按 ARMv8.0 生成，在 A8X 上不陷入内核模拟、不混进测量；Mac 上同样能跑）
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <mach/mach_time.h>
#include "fp16.h"
typedef struct { uint64_t r[31], sp, nzcv, fpsr, fpcr, pad; uint64_t v[32][2]; } st;
_Static_assert(sizeof(st) == 800, "state");
__attribute__((noinline)) static void call(fn f, st *s) { f(s); __asm__ volatile("" ::: "memory"); }
static uint64_t z = 0x2545F4914F6CDD1Dull;
static uint64_t rnd(void) { uint64_t x = (z += 0x9E3779B97F4A7C15ull); x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9ull; x = (x ^ (x >> 27)) * 0x94D049BB133111EBull; return x ^ (x >> 31); }
static const uint16_t SPECIAL[] = {0x0000, 0x8000, 0x3C00, 0xBC00, 0x7C00, 0xFC00, 0x7E00, 0xFE00, 0x7D00, 0x7C01, 0xFD55, 0x0001, 0x8001,
                                   0x03FF, 0x0400, 0x7BFF, 0xFBFF, 0x3555, 0x3BFF, 0x3C01};
static uint16_t half(void) { return (rnd() & 3) ? (uint16_t)rnd() : SPECIAL[rnd() % (sizeof SPECIAL / 2)]; }
static int equal(long N) {
  int bad_sites = 0; long covered = 0;
  for (int k = 0; k < NSITES; k++) {
    const site *S = &SITES[k]; long diff = 0;
    for (long it = 0; it < N; it++) {
      st e, o[2];
      for (int i = 0; i < 31; i++) e.r[i] = rnd();
      for (int i = 0; i < 32; i++) { e.v[i][0] = rnd(); e.v[i][1] = rnd(); if (rnd() & 1) e.v[i][0] = (e.v[i][0] & ~0xFFFFull) | half(); }
      if (S->kind == 0 && (rnd() & 3) == 0) e.v[S->m][0] = (e.v[S->m][0] & ~0xFFFFull) | (e.v[S->n][0] & 0xFFFF);   // 相等的情况
      e.sp = 0; e.nzcv = (rnd() & 15) << 28; e.fpsr = (rnd() & 1) ? 0 : (rnd() & 0x9F); e.fpcr = 0; e.pad = 0;
      fn F[2] = {S->nat, S->det};
      for (int v = 0; v < 2; v++) { o[v] = e; call(F[v], &o[v]); }
      int bad = o[0].sp != o[1].sp || (o[0].nzcv & 0xF0000000) != (o[1].nzcv & 0xF0000000) || o[0].fpsr != o[1].fpsr ||
                memcmp(o[0].v, o[1].v, sizeof o[0].v);
      for (int i = 0; i < 31; i++) if (i != 18 && i != S->dead && o[0].r[i] != o[1].r[i]) bad = 1;
      if (bad) {
        if (diff < 3) printf("  不同 %s：nzcv %llx/%llx fpsr %llx/%llx h%d=%04llx h%d=%04llx\n", S->name,
                             (unsigned long long)o[0].nzcv, (unsigned long long)o[1].nzcv, (unsigned long long)o[0].fpsr, (unsigned long long)o[1].fpsr,
                             S->n, (unsigned long long)(e.v[S->n][0] & 0xFFFF), S->m, (unsigned long long)(e.v[S->m][0] & 0xFFFF));
        diff++;
      }
    }
    if (diff) printf("%4d %-40s %ld 组输入，%ld 处不同\n", k, S->name, N, diff);
    bad_sites += diff != 0; covered += S->count;
  }
  printf("EQUAL FP16：%d 种形状不一致（共 %d 种，覆盖缓存里 %ld 处）\n", bad_sites, NSITES, covered);
  return bad_sites;
}
static int timing(long N) {
  mach_timebase_info_data_t tb; mach_timebase_info(&tb); double sn = 0, sd = 0; int n = NSITES < 40 ? NSITES : 40;
  for (int k = 0; k < n; k++) {
    const site *S = &SITES[k]; st e, s; memset(&e, 0, sizeof e); e.v[S->n][0] = 0x3C00; e.v[S->m][0] = 0x3555;
    fn F[3] = {S->nop, S->nat, S->det}; double t[3];
    for (int v = 0; v < 3; v++) { uint64_t a = mach_absolute_time(); for (long i = 0; i < N; i++) { s = e; call(F[v], &s); } t[v] = (double)(mach_absolute_time() - a) * tb.numer / tb.denom / N; }
    sn += t[1] - t[0]; sd += t[2] - t[0];
  }
  printf("TIME FP16：%d 种形状，每次操作平均 原指令 %.1f ns，跳板 %.1f ns（已扣框架开销）\n", n, sn / n, sd / n);
  return 0;
}
int main(int c, char **v) {
  if (c > 1 && !strcmp(v[1], "equal")) return equal(c > 2 ? atol(v[2]) : 100000) != 0;
  if (c > 1 && !strcmp(v[1], "time")) return timing(c > 2 ? atol(v[2]) : 100000);
  fprintf(stderr, "用法：fp16_check equal N | time N\n"); return 2;
}
