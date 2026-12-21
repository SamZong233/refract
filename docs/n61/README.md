# N61 文档

iPhone 6，A8 `t7000`，原机系统 iOS 12.5.8，build 16H88。

| 项目 | 规格 |
| --- | --- |
| 内存 | 1 GB |
| 屏幕 | 4.7 英寸，750×1334 |
| PMU | d2186 |
| 触摸芯片 | `multi-touch,n61` |
| Wi-Fi | BCM4345，固件前缀 `tempranillo` |
| 基带 | Mav10 |
| 充电 IC | SN2400 |
| codec | CS42L67 |

## 目标

| 系统 | build | 状态 | 文档 |
| --- | --- | --- | --- |
| iOS 16.7.16 | 20H392 | 可用，含 5 GHz Wi-Fi，已实机验证 | [16.md](16.md) |
| iOS 15.8.8 | 19H422 | 已接入补丁链，未构建、未上机 | 见下 |
| iOS 14.8 | 18H17 | 已接入补丁链，未构建、未上机 | 见下 |
| iOS 13.7 | 17H35 | 已接入补丁链，未构建、未上机 | 见下 |

13、14、15 没有 N61 / N71 的 IPSW，也没有 iPhone 6 可上机，KC、DT、rootfs 只做过静态与补丁清单检查。这三个目标在 `ports/n61.py` 里标了 `"experimental": True`：除了 `list` 和 `--dry-run`，各阶段都要加 `--allow-experimental` 才会执行（GUI 用 `python3 gui.py --allow-experimental` 启动），构建时还会在 stderr 打印实验性警告（`patches/device/n61/experimental.py`）。

## 代码结构

- `ports/n61.py` 的 `patch_groups` 依次为 `shared`、`device/t7000`、`device/t7000/<系统>`、`device/n61`。16 另加 `device/n61/ios16`。
- `device/t7000` 是 A8 通用组，N56 与 N61 共用。`device/n61` 只放 N61 自己的东西：机型文件、DT 基底、构建输入。
- 机型数值集中在 `patches/device/t7000/models/n61.py`，包括 Wi-Fi 前缀与摘要、触摸合并值、CommCenter 产品表、热管理、运动偏移、原机内核摘要，以及 16 的 telephony 与 motion 就绪标志。补丁里没有机型分支，缺哪一项会直接报错。
- 原机材料取自本机 12.5.8 的 IPSW，包括 DT、内核和固件。其余施主见各系统一节。同名补丁 id 只保留一个：`core/patch.py` 的 `discover()` 按（层，文件名）排序，取最后一个；文件名相同时以后加载的组为准。要在 `device/n61` 覆盖通用组的补丁，用与被覆盖补丁相同的文件名。

## 所需 IPSW

都放在 `ipsw/`。本机 12.5.8 对所有系统必备，其余按系统：

```text
ipsw/iPhone_4.7_12.5.8_16H88_Restore.ipsw           # 原机，所有系统
ipsw/iPhone_4.7_13.7_17H35_Restore.ipsw             # 13，N71 UI 资源
ipsw/iPhone_4.7_14.8_18H17_Restore.ipsw             # 14，N71 UI 资源
ipsw/iPhone_4.7_15.8.8_19H422_Restore.ipsw          # 15，N71 rootfs
ipsw/iPhone_5.5_13.7_17H35_Restore.ipsw             # 13，N66 内核与设备树底料
ipsw/iPhone_5.5_14.8_18H17_Restore.ipsw             # 14，N66 内核与设备树底料
ipsw/iPhone_5.5_15.8.8_19H422_Restore.ipsw          # 15，N66 内核与设备树底料
ipsw/iPad_64bit_TouchID_13.7_17H35_Restore.ipsw     # 13，J96
ipsw/iPad_64bit_TouchID_14.8_18H17_Restore.ipsw     # 14，J96
ipsw/iPad_64bit_TouchID_15.8.8_19H422_Restore.ipsw  # 15，J96
```

16 的 IPSW 见 [16.md](16.md)。

目标名是 `n61-ios13`、`n61-ios14`、`n61-ios15`、`n61-ios16`，命令与 N56 相同：

```sh
sudo .venv/bin/python refract.py --device n61 all --system new:<版本>
```

## 各系统

### iOS 16.7.16

见 [16.md](16.md)。

- 可用：开机、显示、GPU、触屏、前后摄像头、USB、激活、越狱、基带通话、Wi-Fi 2.4 / 5 GHz、蓝牙、充电、音频、震动、NFC、ALS。
- 不可用：运动传感器。`MOTION_16_READY` 为 False，dyld cache 阶段会跳过并告警，不套用 N56 的值。要补需从 N61 固件取 provider、caps 表项与硬件枚举。
- 未回归：iCloud 备份，它是 N56 的补丁，N61 没单独测。
- 未验证：Touch ID，同 N56（见 N56 的 [16.md](../n56/16.md)）。
- 沿用 N56 的值：`telephony` 的 DIAG HSIC 位置，只影响 USB 诊断。相机能力位按 N56 写，iPhone 6 无 OIS，需按 N61 原生表核。

### iOS 15.8.8

复用 N56 的 15 补丁组。

- iPhone 施主 rootfs 一律取 4.7 英寸的 N71，由 `rootfs_alias` 把补丁里的 `n66` 角色换成 `n71`。内核与设备树底料仍取 N66。
- 机型差异来自 `models/n61.py` 与设备清单：Wi-Fi 摘要与 hashstore 克隆、触控、蓝牙身份、相机条目名、基带板名、热管理、运动表项。
- 未核实：运动表项相邻 +4；`audio_final` 的 N61 原生内核摘要。构建时 before 字节或摘要不符会直接报错。
- N71 的 15.8.8 IPSW 与 `n71ap` 设备类是按文件名和 build 推的。N66 的 `SystemImageID` 校验已去掉，版本与 build 校验保留。

### iOS 14.8 与 13.7

复用 N56 同版本补丁。

- UI 资源取 N71，由 `ui_resource_profile` 控制。iPhone 6 与 6s 同为 4.7 英寸 @2x，缺的资源回退 N66。
- Wi-Fi：13 的内核按 `barbera` 名查固件，N61 板上是 `tempranillo`。所以 hashstore 键保持 `barbera`、字节取原机，部署时另存一份 `barbera` 名，由 `b1_alias_barbera` 控制。14 的 hashstore 直接用原机字节。
- 基带：13 的 CommCenter 产品表把 N61，product `0x1a`，指到 Mav10 分支。14 的产品指令与机型无关。
- 仍是 N56 的值，没有按 N61 取证：13 与 14 的 thermal，13 的蓝牙身份。
- 13 与 14 的这些取值都没有用 N61 的 IPSW 核实过。

## 加一个新系统

1. 在 `ports/n61.py` 的 `PORTS` 里加一条。`patch_groups` 带上 `shared`、`device/t7000`、`device/t7000/<系统>`、`device/n61` 与 `device/n61/<系统>`，`source_profiles` 指定 donor 与 build。`device/n61` 放跨系统共用的机型文件。
2. 在 `patches/device/n61/<系统>/` 下建 `inputs.py` 作派生输入，`dt/base.py` 作 DT 基底，再按需要加 `rootfs/` 和 `impl/kc/`。
3. 机型值从本机 12.5.8 里取，写进 `patches/device/t7000/models/<机型>.py`。不同 SoC 另建 `device/<SoC>` 组。要取的有 `DeviceTree.n61ap`、`C-4345__s-B1/tempranillo.*` 和 bcm4350 配置表。
4. 任何会改变模块集或 `models/` 里 `*_READY` 标志的改动，都要让 `checkpoint_version` 跟着变，否则会复用旧 dyld cache。
5. 实机验证通过后再更新本表与 `16.md` 的状态列。

## 注意

- 本目录只写结论与方法，不放固件、不放 IPSW、不放构建产物。
- 设备相关数值，如偏移、文件名、尺寸，请以实机或 `ioreg`、`stat` 输出为准，写进文档时附上取证方式。
