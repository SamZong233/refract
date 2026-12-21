// refract-rotate 的转屏遮罩接口：rotate_overlay.m（AppKit + Core Animation）实现，rotate.c 调用。全部只在主线程调用。
#pragma once
#include <stdbool.h>

bool overlay_init(void);            // 建 NSApplication（Accessory）与黑色遮罩面板（建好窗口与图层，主循环跑起来后预热一次）
void overlay_run(void);             // 跑主循环（[NSApp run]），取代 CFRunLoopRun
bool overlay_reduce_motion(void);   // 辅助功能"减少动态效果"
bool overlay_show(void);            // 按当前屏幕摆好（边长取屏幕长边的正方形，两个方向都盖住）并放到最前；黑色图层的不透明度不变。
                                    // 本次过渡已经显示时（恢复前再调）不再移动、排序窗口。锁屏时还要放进锁屏空间，做不到就撤下并返回 false
void overlay_animate(double alpha, double seconds, unsigned seq);   // seconds<=0 立即设定、无回调；否则动画，结束回调。
                                    // 系统负载很高时实际时长会再缩短（不会更长），完成回调只会更早
void overlay_hide(void);            // 立即看不见；窗口留着复用，空闲一阵后才 orderOut

void overlay_animation_done(unsigned seq);   // 由 rotate.c 实现：动画结束（seq 为发起时传入的序号）
