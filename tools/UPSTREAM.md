# 工具

macOS 安装完整 Xcode（`refract-jb-info`、`create_systembag` 使用 iPhoneOS SDK）；Linux 改用 clang/ld64.lld 与 `tools/ios-minimal-sdk/include` 交叉编译，不需要 Xcode。然后在仓库根目录运行：

```sh
python3 -m pip install -r requirements.txt
python3 tools/setup.py
```

| 上游 submodule | 用途 | 本地路径 |
| --- | --- | --- |
| [SSHRD_Script](https://github.com/verygenericname/SSHRD_Script) | gaster、irecovery、iBoot64Patcher、KPlooshFinder、sshpass、iproxy | `tools/SSHRD_Script/Darwin/` |
| [Legacy iOS Kit usbmuxd](https://github.com/g1lbertJB/g1lbertJB) | Linux x86_64 USB multiplexing daemon for ramdisk SSH; GPL-3.0 | `tools/vendor/linux/x86_64/usbmuxd-legacykit` |
| [img4lib](https://github.com/xerub/img4lib) | IMG4 解包、封装 | `tools/img4lib/img4` |
| [dualra1n](https://github.com/dualra1n/dualra1n) | Kernel64Patcher、kairos、dtree_patcher；iOS14 的 fsck 与 apfs.fs | `tools/dualra1n/binaries/Darwin/`；复制到 `donors/projects/dualra1n-bin/apfsios14` |
| [gaster](https://github.com/verygenericname/gaster) | DFU 利用与 iBoot 解密，从源码构建 | `tools/SSHRD_Script/Darwin/gaster` |
| [devicetree-parse](https://github.com/khanhduytran0/devicetree-parse) | DeviceTree 解包与重打包 | `tools/devicetree-parse/devicetree-repack` |

版本固定在 submodule gitlink，可用 `git submodule status` 查看。setup 只拉取所需工具；img4 使用上游 lzfse 和 macOS CommonCrypto 本地构建。dualra1n 使用稀疏检出，仅展开 Darwin 工具和许可证。

setup 还会下载官方 [checkra1n 0.12.4](https://checkra.in/releases/) DMG，校验 SHA-256 后把用户态提取到 `donors/checkra1n/`，见 `tools/fetch_checkra1n.py`。

本机额外工具可放在 `tools/bin/`。

Legacy iOS Kit `usbmuxd` SHA-256: `428b9ae3faa05bdf816266d5e280e83657d79823c3080acf45449e6470b4c16f`。Linux x86_64 的 ramdisk SSH 阶段会临时停止 systemd 的 `usbmuxd.service`、以前台模式启动该二进制，命令退出时终止它并恢复原本处于 active 的系统服务。

## 预编译 Linux 二进制的校验

`tools/vendor/linux/x86_64/` 下的预编译二进制会以 root 运行。它们的 SHA-256 记在 `core/vendor.py` 的 `MANIFEST` 里，执行前（usbmuxd、apfs-fuse）和放进 PATH 前（codesign shim 用的 ldid）都会核对，不一致就拒绝执行：

| 文件 | SHA-256 | 源码 |
| --- | --- | --- |
| `apfs-fuse` | `fd497ea3631ad610846ae683bcdbfe31291b6ad0240d6146d572bad2ef1777b7` | sgan81/apfs-fuse @ `66b86bd525e8cb90f9012543be89b1f092b75cf3`（`tools/build_apfs_fuse.py`） |
| `ldid` | `5ff5d547213b7a6bb1a8c5de38ca2a754eb13c206d5a1373a4e09b2e29285923` | ProcursusTeam/ldid @ `18255c55405ab1702d8677bf42018eadc76e0b87` + refract 补丁（`tools/build_ldid.py`） |
| `usbmuxd-legacykit` | `428b9ae3faa05bdf816266d5e280e83657d79823c3080acf45449e6470b4c16f` | Legacy iOS Kit |

哈希对不上时，`tools/build_apfs_fuse.py` / `tools/build_ldid.py` 会从固定 commit 重新构建，并把本机产物的哈希记进 `tools/bin/vendor-built.json`（不入库），之后同样放行。换提交进仓库的二进制时，同步更新 `core/vendor.py` 和上表。

Python 依赖（`requirements.txt`）目前只固定版本，没有用 `pip --require-hashes`：各平台 / Python ABI 的 wheel 哈希需要联网从 PyPI 逐个核对后才能写进去。要加时，为每个依赖的所有 wheel 与 sdist 写 `--hash=sha256:…`，并在 `refract_deps.py` 的 pip 命令里加 `--require-hashes`。
