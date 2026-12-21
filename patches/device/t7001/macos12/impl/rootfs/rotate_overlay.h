// refract-rotate 的转屏遮罩接口：rotate_overlay.m（AppKit）实现，rotate.c 调用。全部只在主线程调用。
#pragma once
#include <stdbool.h>

bool overlay_init(void);            // 建 NSApplication（Accessory）与黑色遮罩面板（不显示）
void overlay_run(void);             // 跑主循环（[NSApp run]），取代 CFRunLoopRun
bool overlay_reduce_motion(void);   // 辅助功能"减少动态效果"
bool overlay_show(void);            // 按当前屏幕摆好（边长取屏幕长边的正方形，两个方向都盖住）并放到最前；透明度不变。
                                    // 锁屏时还要放进锁屏空间，做不到就撤下并返回 false
void overlay_animate(double alpha, double seconds, unsigned seq);   // seconds<=0 立即设定、无回调；否则动画，结束回调
void overlay_hide(void);            // 撤下（窗口留着下次复用）

void overlay_animation_done(unsigned seq);   // 由 rotate.c 实现：动画结束（seq 为发起时传入的序号）
