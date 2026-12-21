<div align="center">

<img src="docs/assets/logo.png" width="160" alt="Refract">

# Refract

**让 Apple 已停止支持的老设备跑上更新的系统**

Refract 原名 `n56-patcher`。

> *A million stories come to an end, and a million stories go on, retold.*
>
> — Arcaea

停止支持的那天，这些设备的故事并没有写完。新的系统穿过旧的硬件，像光穿过玻璃，方向偏折了，仍是同一束光。

所以叫它 Refract，折射。

简体中文 · [English](README.en.md) · [繁體中文](README.zh-TW.md) · [日本語](README.ja.md)

![Host](https://img.shields.io/badge/Host-macOS%20%2B%20Xcode-30363D?style=flat-square)
![Language](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-GPL--3.0-blue?style=flat-square)

[网站](https://celestialsayuki.com/refract/) · [支持的设备](#支持的设备) · [快速开始](#快速开始) · [参与开发](#参与开发) · [作者](#作者) · [支持项目](#支持项目)

</div>

---

Refract 把为新机型发布的系统移植到老设备上：iPhone 上的新版 iOS，也包括在 iPad 上运行的 macOS。从同代芯片的 donor 固件重建内核集合、设备树、TrustCache 和启动镜像，把缺失的驱动与用户态组件移植过来，装在原机系统旁边的独立卷上，经 DFU 启动。原机系统保留可用，多个系统可以并存。

每个目标是“设备 × 系统”，例如 `n56-ios16`、`j81-macos12`。设备、系统与移植配置分开描述，新设备只需加自己的配置和补丁，见 [代码结构与新增设备](docs/patch-layout.md)。

> [!WARNING]
> 本工具会在设备上创建卷并写入系统，操作前请自行备份。本项目与 Apple 无关，按现状提供，风险由使用者自行承担。

## 支持的设备

| 设备 | 芯片 | 原机系统 | 已移植系统 | 文档 |
| --- | --- | --- | --- | --- |
| iPhone 6 Plus（`n56`） | A8 | iOS 12.5.8 | iOS 13.7、14.8、15.8.8、16.7.16 | [docs/n56](docs/n56/README.md) |
| iPhone 6（`n61`） | A8 | iOS 12.5.8 | iOS 13.7、14.8、15.8.8、16.7.16 | [docs/n61](docs/n61/README.md) |
| iPad Air 2（`j81`） | A8X | iPadOS 15.8.8 | macOS 12.6 | [docs/j81](docs/j81/macos12.md) |

N61 只有 16.7.16 在实机验证过，13.7、14.8、15.8.8 已接入补丁链，尚未构建和上机，选这三个目标构建时会打印实验性警告。J81 的 macOS 12.6 已在实机运行，可用与不可用的功能见它的文档。

每台设备各系统所需的 IPSW、可用功能和技术结论都在它的文档里。

## 快速开始

### 1. 准备环境

完整安装流程需要 Xcode 的 iPhoneOS SDK；只做离线宿主构建时，Command Line Tools 即可。项目要求 Python 3.10+，推荐创建独立环境，不修改 macOS 自带 Python：

```sh
git clone --recursive https://github.com/CelestialSayuki/refract.git
cd refract
tools/bootstrap.sh
source .venv/bin/activate
```

已有源码、仅修复 Intel / ARM 工具架构时，使用 `tools/bootstrap.sh --host-only`。可运行 `python tools/doctor.py --target n56-ios15` 检查宿主环境。使用 sudo 时请显式指定 `.venv/bin/python`，避免退回系统 Python。

Python 依赖不入库：`tools/bin/pydeps/` 由 `tools/setup.py` 按当前系统、CPU 和 Python ABI 现场安装并校验（macOS 装 `libcapstone.dylib`，Linux 装 `libcapstone.so`），换机器或换 Python 后重新运行即可。只需重装依赖时可执行 `python3 tools/setup.py --deps-only`。

`tools/setup.py` 会生成 `donors/`（checkra1n 用户态、apfs 工具等）并从源码构建 gaster；之后缺的 donor 和 IPSW 派生输入由 `refract.py init` 补齐（`all` 会自动先跑）。首次构建需设备处于 DFU，用于解密 iBSS、iBEC。

下载 checkra1n 时若报 `CERTIFICATE_VERIFY_FAILED`，是 python.org 版 Python 没装根证书：脚本会自动改用系统证书或 `curl`；也可运行 Python 目录下的 `Install Certificates.command`，或手动下载 0.12.4 DMG 后用 `CHECKRA1N_DMG=/path/checkra1n.dmg python3 tools/setup.py` 离线完成。

### 2. 下载 IPSW

按设备文档的清单从 Apple 下载 IPSW，文件名不变，放入 `ipsw/`。首次需要 rootfs 时，流程会把 DMG 提取到 `ipsw/cache/`，之后直接复用。

### 3. 安装与启动

设备进入 DFU，识别分区后新建并安装一个系统：

```sh
.venv/bin/python refract.py slots identify
sudo .venv/bin/python refract.py all --system new:16
# 之后开机：
.venv/bin/python refract.py boot --system 16-1
# 越狱安全模式（本次开机不跑 rc.d、不加载越狱守护进程）：
.venv/bin/python refract.py boot --system 16-1 --safe-mode
# 本地网页界面，写盘阶段需要 sudo：
sudo .venv/bin/python gui.py
```

`devices/` 下只有一台设备时自动选它；有多台时用 `--device <设备>` 指定。

```mermaid
flowchart LR
  A["缺文件时解密 iBSS、iBEC"] --> B["进 ramdisk"] --> C["重提 IM4M"] --> D["安装"] --> E["构建"] --> F["启动"]
```

> [!IMPORTANT]
> - 第一次发启动链时，Refract 在 iBEC 里往 NVRAM 写一个随机标记 `refract-id`。刷机会清掉它，下次发启动链时 Refract 发现标记没了，就把这台设备以前的记录挪进 `state/<设备>/stale/`，开一份新的，需要重新 `extract-im4m`、快照、安装。IM4M 一换，启动包会自动重签。
> - `--dry-run` 只打印流程，不访问设备，不写设备，也不生成构建产物。
> - 多系统分区、启动和 donor 快照见 [docs/volumes.md](docs/volumes.md)。
> - 网页界面支持简体中文、English、繁體中文、日本語，在顶栏切换；控制台日志来自命令行，保持中文。

### 本地目录

以下目录已加入 Git 忽略规则：

| 目录 | 内容 |
| --- | --- |
| `ipsw/` | 自行下载的 IPSW；派生输入由构建自动生成到 `ipsw/cache/derived/` |
| `donors/` | `tools/setup.py` 生成的固件输入 |
| `state/<设备>/<ECID>/<标记>/` | 这台设备这一次刷机后的状态：IM4M、系统与分区记录、donor 快照、LLB 备份 |
| `build/` | 生成结果 |

## 参与开发

欢迎贡献新设备、新系统和修复，请先读 [CONTRIBUTING.md](CONTRIBUTING.md)。代码结构见 [docs/patch-layout.md](docs/patch-layout.md)，上游工具见 [tools/UPSTREAM.md](tools/UPSTREAM.md)。

## 作者

**CelestialSayuki（Celestial紗雪）**，电子科技大学电子工程专业在读，Apple 开发者。

| 平台 | 账号 |
| --- | --- |
| GitHub | [@CelestialSayuki](https://github.com/CelestialSayuki) |
| X | [@CelestialSayuki](https://x.com/CelestialSayuki) |
| Telegram | [@CelestialSayuki](https://t.me/CelestialSayuki) |
| Bilibili | [Celestial紗雪](https://space.bilibili.com/514518697) |
| 邮箱 | [CelestialSayuki@qq.com](mailto:CelestialSayuki@qq.com) |
| 个人主页 | [infodrop.cn](https://infodrop.cn) |

## 支持项目

如果这个项目帮到了你，欢迎[打赏支持](DONATE.md) 🥺

说句心里话：为了把新系统一点一点跑起来，这个项目到现在光 AI 就用掉了 **3000 多美元额度** 的 token……如果它帮你省了时间，请我喝杯奶茶也好，一块两块都是莫大的鼓励 🥺🙏

## 许可证

本项目以 [GPL-3.0](LICENSE) 授权。`tools/checkra1n-kpf/` 保留上游 PongoOS 的 MIT 协议，见各文件头；submodule 遵循各自上游的协议。仓库不包含 Apple 固件，IPSW 不在本协议授权范围内。
