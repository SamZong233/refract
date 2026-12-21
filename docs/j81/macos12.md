# J81 · macOS 12.6

iPad Air 2（J81 / A8X）上的 macOS 12.6（21G115），系统装在独立的 `macOS 12` / `macOS 12 - Data` 卷上。内核用原机 iPadOS 15.8.8（19H422）的，用户态是 macOS 12.6 原版，arm64e 改写成 A8X 能跑的 arm64。

| 项目 | 规格 |
| --- | --- |
| SoC | A8X `t7001`，arm64（无 PAC、无 LSE） |
| 内存 | 2 GB |
| PMU | d2207 |
| 触摸芯片 | `multi-touch,j82` |
| codec | cs42l81 |
| 充电 IC | k48 |
| 存储 | 16 GB NAND，APFS 容器按 macOS 层级合成 `disk1`，卷名 `disk1sN` |

## 可用

| 功能 | 说明 |
| --- | --- |
| 显示与触摸 | 横屏由 SkyLight 内部合成，自动旋转只在两个横屏方向间切换并经黑场过渡（见下文“转屏与触摸”）；触摸翻译成指针、滚动（带惯性）、长按右键、双指轻点右键、捏合缩放；落在屏幕键盘或其浮动按钮上的触摸按下即按下（可按住连发），不做长按右键 |
| Wi-Fi、蓝牙 | 蓝牙键盘配对可用 |
| 音频、摄像头 | 麦克风录音要 GUI 用户身份并授权（TCC） |
| Touch ID | 录入可用；解锁要开 `kbtoken`（双系统默认不开，此时解锁退回密码，见"Touch ID 与设备钥匙包"） |
| 睡眠与唤醒 | 睡眠后按电源键从内存唤醒，已实测 1 分钟与 5 分钟两轮 |
| 电池 | 健康状态与最大容量正常显示；充电提示音可用 |
| Apple ID | 可登录，两步验证页面是 WebKit，需要网络通畅（网络差时会卡到 30 秒超时） |
| 屏幕键盘 | `refract-osk`：仿 iPad 布局，系统输入法（如拼音）可用；登录窗口、设置助理常驻显示，锁屏时显示在锁屏界面上方；桌面上由菜单栏的键盘按钮开关（菜单栏用不了时换成可拖动的浮动圆按钮），登录时恢复上次的开关状态；默认让菜单栏常显（全屏 App 里也显示） |
| 磁盘 | "关于本机 → 储存空间"显示内置磁盘图标 |
| JIT | WebKit 的 JIT 可用，PAC 指令由内核陷入模拟 |
| iPad 激活栈 | iPadOS 的 `mobileactivationd` 与 `fairplayd.A2` 改名并列装在系统卷，向 Albert 完成真激活，状态 `Activated`（见"iPad 激活栈"） |
| 推送（apsd） | apsd 使用 iPad 激活出的设备身份连接 APNs：`apsctl status` 中 production 环境 `courier status: Connected`，已收到公共令牌 |

## 不可用

| 功能 | 现状 |
| --- | --- |
| FileVault | 不可用。A8X 的 sepOS 不提供 macOS 的卷密钥绑定与启动前解锁；`kc.securetoken` 只是软件 SecureToken（解锁记录存 Data 卷），不是真 FileVault。 |
| 查找我的 Mac | 开不了。它的令牌 `fmm-mobileme-token-FMM` 要存进 NVRAM，common 分区太小，`hk_nvram_perm` 拦了所有 `fmm-*`（见"Wi-Fi 与蓝牙"的 NVRAM 一条）。 |

## Touch ID 与设备钥匙包

### 链路

- **录入**：`TouchID.prefPane` 带一条弱依赖 `bkenrollfix.dylib`。面板要发 CredentialSet（A8X 的 sepOS 回 0x101）时，dylib 取面板里的登录明文，在 GUI 会话里 spawn `refract-bktok`；bktok 用 AppleKeyStore selector 0x26 对会话包 -3（`kc.aks_session` 解析成登录用户的包）算出 AuthToken，面板改用 `authtoken` 录入。`biometrickitd`（`biometrickit.py`）把 catacomb 改走 SU 命令、录入命令的设备组清零，模板存在 root 的 `Library/Catacomb`，只可靠支持 uid 501。录入不依赖设备包口令。
- **解锁**：锁屏/登录窗口经 LocalAuthentication（coreauthd）问 biometrickitd，后者读 SEP 的 SKS 状态（Mesa 命令 39）。位 3（0x8）是解锁令牌，`biometrickit.py` 只补位 9（0x200），其余如实上报；令牌在且没有锁定位时才去匹配。匹配成功后 loginwindow 走 PAM，pam_aks 要求用户钥匙包是解开的，`touchid_unlock.py` 让锁屏不锁用户包（A8X 的 sepOS 解不开 macOS 的用户包）。
- **为什么要设备包口令**：A8X 的 iOS sepOS 只在设备钥匙包（systembag，AKS handle 0）有口令、并用口令解开过时才发解锁令牌，否则匹配报 FingerOnTokenExpired。`refract-kbtoken`（LaunchDaemon `com.refract.kbtoken`）在 biometrickitd 起来后给设备包设随机口令；令牌每用一次就没了，看门狗"锁上设备包再用口令解开"重发（不改口令），不行才清口令重设（改口令，每次开机限 64 轮）。
- **锁定**：连续输错后 SEP 置锁定位（0x02/0x04/0x10/0x40/0x100），loginwindow 提示输入密码。密码解锁后 `refract-osk` 发 `com.refract.unlocked`，kbtoken 再做一次"锁上再解开"复位。这个通知谁都能发：IOConsoleUsers 明确显示锁着/未登录时不复位，两次复位至少隔 60 秒（逐次翻倍，上限 1 小时）。21G115 的会话字典里没有 `CGSSessionScreenIsLocked`，所以这层防护主要靠限速。

### 风险与默认值

- **数据静态保护形同虚设（设计如此）**：口令明文存在 `/private/var/db/refract-kbtoken`（root 600），锁屏不锁用户钥匙包，checkm8 设备的启动链又无法保护，拿到设备的人能读出 Data。
- **双系统风险（issue #34，未上机证实）**：设备包和 iPadOS 共用同一个 effaceable BAG1。改设备包口令（设或清）后，如果原生代码以 EFFACEABLE ROLL 方式保存 systembag，BAG1 被换掉，iPadOS 的 `systembag.kb` 从此解不开。所以：
  - 单系统（macOS 占了原机 System/Data，没有其他系统）：自动开启；
  - 双系统：**默认不开**，不写 `/usr/libexec/refract-kbtoken.allow`，不装新任务；
  - 明知风险仍要开启：`REFRACT_KBTOKEN_DUALBOOT=1`（或目标里 `touchid_kbtoken_dualboot: True`）再装一次。

### 不开 kbtoken 时

- 指纹可以录入；锁屏和登录窗口提示"需要输入密码"，不会尝试指纹，密码照常。其他用到 Touch ID 的地方（App 内验证、`sudo` 等）预计同样退回密码（未上机确认）。
- 第一次打开触控 ID 面板时弹说明（可勾"不再提示"，记在 `com.refract.touchid`）。
- 旧安装（kbtoken 一直开着）留在 Data 卷上的 `/Library/LaunchDaemons/com.refract.kbtoken.plist` 重装后还在，会拉起新的 kbtoken。它见没有 allow 文件就只清理、不改口令：
  - 设备包无口令：口令文件改名为 `refract-kbtoken.stale`（不删，以防磁盘上还有带口令的旧包），删掉旧任务并卸载；
  - 设备包还带旧口令：保留任务，只在设备包上锁时用旧口令解开，日志提示手动清除。
- 手动命令（root，ssh 登录 macOS 后）：

  ```sh
  /usr/libexec/refract-kbtoken --status                     # 只读：设备包状态、SKS 状态、相关文件
  /usr/libexec/refract-kbtoken --clear-passcode             # 只打印风险说明
  /usr/libexec/refract-kbtoken --clear-passcode --confirm   # 用存下的口令把设备包清回无口令（issue #34 风险同设口令）
  ```

### 上机核对 BAG1 有没有被换

`refract-systembag` 每次开机都用 BAG1 locker 解 `Data:/keybags/systembag.kb`，并要求 locker 的 IV 等于文件里的 `_MKBIV`。所以：kbtoken 跑过之后**重启一次**，macOS 照常进桌面（加载失败的话 Data 读不了，进不了桌面），且 `stat /System/Volumes/Data/keybags/systembag.kb` 的修改时间还是安装那天，就说明 BAG1 没换过，iPadOS 的 `systembag.kb` 也还解得开。如果文件被改写过，或 `/private/var/keybags/` 下出现了新的 `systembag.kb`，就说明有原生代码保存过设备包，要在 ramdisk 下比较 BAG1 locker 的 IV 和原机 Data 里 `systembag.kb` 的 `_MKBIV`。

## iPad 激活栈

`rootfs.ios_activation` 把 iPadOS 15.8.8 的 `mobileactivationd`、`fairplayd.A2` 原样搬来，改成 `refract-ios-mad`、`refract-ios-fairplayd`，Mach 服务名换成 `com.refract.*`，与 macOS 自带的同名守护进程并存。

- 以 LaunchAgent（`gui/501`）运行，只在有客户端连接时拉起，**需要有人登录**：SEP 引用密钥只能在用户会话域里创建。状态目录归 uid 501。
- 缺的库由桩 dylib（`tools/ios_activation/stubs.m`）顶替：lockdown、ReverseProxy、ManagedConfiguration、FindMyDevice、MobileStoreDemoKit，并转发容器目录、钥匙串、服务名查找，把 `__progname` 改回原名（FairPlay 按它放行）。
- MSUDataAccessor 要读 DT `/chosen` 的 `boot-uuid`、`boot-objects-path`，iOS 的 DT 没有，桩库在 mad 进程内拦截并返回固定值（**不能写进 DT**：内核看到 `boot-uuid` 会按它找根卷，开机 panic）；`apticket.der` 放在系统卷 `System/Volumes/Preboot/<标识>/System/Library/Caches/`，Preboot 本身不挂载。
- 验证记录用的 CA 放在 `/System/Library/Lockdown/`。mad 默认在未激活时按工厂证书（Raptor）验记录，而 Albert 对如实上报版本的本机下发 iPhone Activation 链，桩库把 `UseFactoryCertificates` 固定为 NO。
- 流程（Tunnel1）：`createTunnel1SessionInfo` → POST `albert.apple.com/deviceservices/drmHandshake` → `createTunnel1ActivationInfo` → POST `deviceActivation` → `handleActivationInfo`。mad 对 `ActivationRandomness` 校验，整个流程必须在同一个 mad 进程里完成。
- 登录后 `refract-ios-activate`（LaunchAgent）检查状态：未激活就按上述流程激活，随后把激活身份（Apple iPhone Device CA 签发的设备证书和私钥，钥匙串组 `lockdown-identities`）导出到投递目录 `/private/var/db/refract-ios-identity/`（归 501）；失败（如没网）每分钟重试。系统域任务 `com.refract.ios.apsd-identity` 监视这个目录，立刻把证书和私钥搬进 root 专用的 `/private/var/db/refract-ios-identity-root/`（root 700、文件 600），内容变了才重启 apsd。私钥能冒充这台 iPad 连 APNs，不留在用户可读的地方。
- apsd 的 arm64e 切片带一条弱依赖 `refract-apsid.dylib`（`tools/apsd_identity/apsid.m`）：root 专用目录里有身份文件时，把 apsd 管理器和信使取身份的几处换成这份身份，不再向 Albert 申请（macOS 的 apsd 自己拼的请求会被判"未知设备"）；没有文件时 apsd 照旧。
- 重启后没有自动登录时守护进程不会运行，登录后才可用。

## Wi-Fi 与蓝牙

- **apple80211 ioctl 权限**（`kc.wlan_ioctl_open`）：按 macOS 的分工，读（`SIOCGA80211`）任何进程都能发，CoreWLAN、菜单栏、设置助理照常列网卡和读状态；写（`SIOCSA80211`：开关电源、关联/断开、信道、国家码、功率、建 AWDL/P2P 接口）要 root 或 iOS 的 `com.apple.wlan.authentication`。macOS 12 的关联、扫描都由 root 的 airportd 代发，普通应用经 XPC 找它。上机核对：普通用户跑 `/System/Library/PrivateFrameworks/Apple80211.framework/Versions/Current/Resources/airport -I` 能出信息；普通用户跑 `airport -z`（断开）失败、`sudo airport -z` 成功；菜单栏能扫到并连上网络。
- **MAC 地址不随机**：macOS 12 没有"私有 Wi-Fi 地址"；iOS 驱动的扫描地址随机化由 iOS 的 wifid 下发，这里没有 wifid，探测和关联都用网卡的真实 MAC（未上机抓包确认）。
- **国家码**：iOS 由 wifid 按定位/基带设驱动的国家码，这里没有 wifid，驱动停在自己的默认区域，部分信道可能只能被动扫描或不可用。目前没有改动。
- **蓝牙串口**：bluetoothd 的 launchd 项包了一层 `/bin/sh`，每次启动 bluetoothd 前先等 `/dev/uart.bluetooth` 出现、建软链接 `/dev/cu.BLTH`、把节点改成 root 独占（0600），再 exec bluetoothd；不再用单独的 `com.refract.bluetooth-uart` 守护进程。波特率仍是 115200，UART 睡眠仍关闭。上机核对：`ls -l /dev/uart.bluetooth /dev/cu.BLTH` 应为 `crw-------  1 root  wheel … /dev/uart.bluetooth` 和 `/dev/cu.BLTH -> /dev/uart.bluetooth`；`sudo launchctl kickstart -k system/com.apple.bluetoothd` 后蓝牙键盘仍能重连。
- **NVRAM**：common 分区只有 2032 字节，睡眠时 SEP 的 ART（`com.apple.System.sep.art`）也存在里面；被 Mac 变量写满后，睡眠时 AppleSEPManager panic（`capturing sleep ART`）。内核钩子 `hk_nvram_perm`（`hooks.S` 的 `.Lnvram_mac_vars`）只拦用户态对下面这些变量的**写**（按 KernelOnly 处理），内核自己不受限；**读和删**放行给 root（以及带 `com.apple.private.iokit.nvram-read-access` / `nvram-write-access` 的进程）：普通用户的 `nvram -p` 看不到它们，`sudo nvram -p` 看得到，`sudo nvram -d <名>` 能删。`*` 结尾的按前缀匹配。

  | 变量 | 谁写 | 说明 |
  | --- | --- | --- |
  | `Bluetooth*`、`bluetooth*` | bluetoothd | `BluetoothInfo`（配对设备，几百字节）、`BluetoothUHEDevices`、`bluetoothInternalControllerInfo` 等；配对记录照常存在 `/Library/Preferences/com.apple.Bluetooth.plist` |
  | `preferred-networks`、`preferred-count` | airportd | 已知 Wi-Fi 给 Mac 固件联网恢复用的副本；系统里的已知网络照常保存 |
  | `fmm-*` | FindMyMacd | `fmm-mobileme-token(-FMM)` 令牌（几百字节以上）、`fmm-computer-name`、远程锁定/抹盘用的 `fmm-*` |
  | `efi-*` | bless、diskmanagementd、固件更新程序 | Mac EFI 的启动设备、恢复、固件更新变量（如 `efi-boot-device(-data)`，XML 设备路径，几百字节） |
  | `LocationServicesEnabled` | locationd | |
  | `prev-lang:kbd`、`prev-lang-diags:kbd`、`lca_has_keyboard` | 语言与地区、Language Chooser | 给 Mac 固件登录界面用（`lca_has_keyboard` 被拦后的处理见 `oobe_keyboard.py`） |
  | `IASInstallPhaseList`、`IASCurrentInstallPhase` | macOS 安装器 | |
  | `SystemAudioVolume`、`SystemAudioVolumeDB` | 音频系统 | Mac 固件的开机音量 |

  - **“查找我的 Mac”开不了**：它的令牌要写进 NVRAM，被拦后开启应当失败（未上机验证具体表现）。这是有意的取舍：令牌一项就能占掉 common 分区的一大块。
  - 名单只放 j81 的 iBoot 不读（iBEC 字符串里没有）、内核权限表也没有专门条目的 Mac 变量。iBoot 读的 `auto-boot`、`boot-args`、`backlight-level`、`battery-health`、`ota-*`、`com.apple.System.boot-nonce` 等不拦。`IONVRAM-SYNCNOW-PROPERTY` / `IONVRAM-FORCESYNCNOW-PROPERTY` 不是存储的变量，只是让内核立即写回，拦了不省空间，也不拦。`boot-image`、`StartupMute`、`SystemAudioVolumeExtension`、`SystemAudioVolumeSaved` 在内核的系统变量表里，体积很小，暂不拦；Apple 芯片 Mac 的 bless 写的 `boot-volume` 也很小，暂不拦。
  - **删掉早先留下的变量**：装这版内核之前（钩子还没有或还拦着删除时）写进去的 Mac 变量会一直占着空间，现在可以删：

    ```sh
    sudo nvram -p | cut -f1 | grep -E '(^|:)(Bluetooth|bluetooth|preferred-|fmm-|efi-|LocationServicesEnabled|prev-lang|lca_has_keyboard|IAS|SystemAudioVolume)'
    sudo nvram -d BluetoothInfo                                # 逐个删，名字照上面列出来的抄
    ```

    写依旧被拦，删掉后不会再长回来。`sudo nvram -c`（清空全部）也会清掉它们，但会连 `boot-args`、`auto-boot` 等一起清，不建议。列表里名字带 `40A0DDD2-77F8-4392-B4A3-1E7304206516:` 前缀的是系统 GUID 下的变量，删时要带上前缀；系统 GUID 下内核另有名单/entitlement 限制，root 也可能删不掉（与这个钩子无关）。
    操作码核对（21G115 宿主内核）：`verifyPermission` 第一个参数 1 读、2 写、3 删、4 Obliterate、5 Reset，钩子只把 2（和未知的 0）判成 KernelOnly。
  - 名单外的 Mac 变量仍能写进来。核对占用：

    ```sh
    sudo nvram -p                                              # 全部变量（名单里的变量普通用户看不到，要 sudo）
    sudo nvram -x -p | wc -c                                        # XML 总长，粗看总量（含标签和 base64，比实际占用大）
    sudo nvram -p | awk -F'\t' '{print length($2), $1}' | sort -rn | head   # 按长度找大变量（%xx 转义后的长度，二进制约放大 3 倍）
    ```

    出现几百字节以上的陌生变量时，确认 j81 的 iBoot 不读它，再把名字加进 `.Lnvram_mac_vars`。

## 内存（2 GB）

内核是 iPadOS 的，带 jetsam：可用内存低于水位线时按档位从低到高杀进程（Mac 的内核没有这一步，所以 macOS 自带的表放在这里不合适）。

- **jetsam 表**（`rootfs.jetsam`）：以 macOS 自带的 `com.apple.jetsamproperties.Mac.plist` 为底，只抬档位、不降。launchd 遇到两份 jetsamproperties 会报错，所以只改原来那一份。档位（0–21）：

  | 档位 | 进程 |
  | --- | --- |
  | 19 | WindowServer、hidd、watchdogd、`com.refract.trackpadd`（触摸）、`com.refract.osk` 与 `com.refract.osk-login`（桌面和登录窗口的屏幕键盘） |
  | 18 | loginwindow、configd、logd、runningboardd、coreservicesd、opendirectoryd、securityd、UserEventAgent、diskarbitrationd、fseventsd、powerd、kernelmanagerd、driverkitd、keybagd、cfprefsd、distnoted、trustd、tccd、sandboxd、`com.refract.osk-grant`、`com.refract.sshd`、`com.refract.console` |
  | 12 | coreaudiod、bluetoothd（蓝牙键盘）、airportd、mDNSResponder、oscard、`com.refract.rotate`、`com.refract.autobrightness` |
  | 11 | Dock、SystemUIServer、控制中心、通知中心、Finder（表里同时写 `com.apple.finder` 和 `com.apple.Finder`，launchd 按哪个查都一样） |
  | 10 | 前台 App（原表的 App 默认值） |
  | 其余 | 原表的默认值，比 App 低，内存紧张时先被杀，用到时由 launchd 再拉起 |

  底表若是 0–210 刻度（macOS 13 起），整表按 ÷10 折回内核的 0–21。不经 launchd 起的进程（终端里跑的命令等）在内核默认档 18。
- **单进程内存上限**：表项里的键是 `Active/Inactive` × `Soft/Hard` `MemoryLimit`（MB）。Soft 不致命：超了只记一次 EXC_RESOURCE，进程照常跑，但内存紧张时 iOS 内核会先杀超了自己上限的进程（highwater，不看档位），launchd 再拉起；Hard 一超就杀。表里没写上限或写 -1 的进程落到 `max_task_pmem=1024` 这个系统级上限，**它是致命的**：超过 1 GB 立即被杀（macOS 自带的表里 WindowServer 就是 -1，在 Mac 内核上等于不限）。所以 WindowServer、hidd、loginwindow、watchdogd、`com.refract.trackpadd`、`com.refract.osk`、`com.refract.osk-login` 另写 1536 MB 的软上限（Active、Inactive 都写，去掉同一项的 Hard 键；原表更大时保留），其余进程的上限沿用原表，失控的普通进程仍在 1 GB 处被杀。
  上机核对：`launchctl print system/com.apple.WindowServer | grep -i jetsam`（应为 `jetsam priority = 19` 和 `jetsam memory limit (active, soft) = 1536 MB`，没有 `hard`）、`launchctl print gui/501/com.refract.osk | grep -i jetsam`、`launchctl print system/com.apple.watchdogd | grep -i jetsam`；被杀的记录看 `log show --last 1h --predicate 'eventMessage CONTAINS "memorystatus"'`。
- **交换文件**（`vm_compressor=4` + `com.refract.swapfile-prefix`）：iOS 内核默认把交换文件建在 `/private/var/vm`（Data 卷），开机任务等 VM 卷挂上后把 `vm.swapfileprefix` 改成 `/System/Volumes/VM/swapfile`。VM 卷 2 分钟内没挂上就以非零退出，launchd 60 秒后重跑，直到设成功；本次开机还没用过交换（`vm.swapusage` 的 total 为 0）时顺手清掉上次残留的 swapfile。结果写统一日志和 `/private/var/log/refract-swap.log`。
  上机核对：`sysctl vm.swapfileprefix vm.swapusage`、`ls -l /System/Volumes/VM`、`log show --last boot --predicate 'senderImagePath CONTAINS "logger" AND eventMessage CONTAINS "swapfileprefix"'`。交换文件每个 1 GB，数量由内核限制；16 GB 机型要留意剩余空间（`df -h /System/Volumes/VM`），APFS 容器满了内核不再建新的交换文件，接着就是 jetsam 杀进程。
- **后台分析**：只关了照片/媒体分析（mediaanalysisd、photoanalysisd，GPU 卡死风险，见 `ipados.py` 的 `disable_background_gpu_analysis`）；Spotlight、Siri 建议、pmset 默认值不动。
- **Hardware 卷**：`com.refract.hardware-volume` 改为常驻的 `refract-hwvol`，阻塞在 kqueue 的文件系统挂载/卸载事件上，diskarbitrationd 卸掉 Hardware 卷就重挂；不再每 3 秒跑一次 `mount | grep`。上机核对：`mount | grep Hardware`、`log show --predicate 'subsystem == "com.refract.hwvol"'`。

## 转屏与触摸

自动旋转默认只在两个横屏方向之间切换，竖着拿时保持当前横屏方向；转屏时整屏先淡入黑色（180 ms），在黑屏下由 SkyLight 重配置显示器，等新角度发布（重配置结束后 0.25 s，屏幕键盘与各应用已重新布局）再淡出（250 ms），视频等内容在黑色下照常播放。开始变黑时就发布"转屏中"，变暗期间的点按会被丢弃；整个黑屏阶段最长 2.4 s，到期无论 SkyLight 是否完成都会恢复画面。锁屏界面上遮罩放进锁屏层级的空间，放不进去时直接切换。"减少动态效果"打开时淡入淡出缩短到 80/120 ms。

偏好在 `com.refract.rotate` 域（用户域优先；全局用 `sudo defaults write /Library/Preferences/com.refract.rotate …`）：`AllowPortrait`（默认 NO，设为 YES 后四个方向都转）、`FadeEnabled`（默认 YES）、`FadeOutMs`（默认 180，0–400）、`FadeInMs`（默认 250，0–1000）。数值要用 `-int` 写入，无效值按默认值处理。改完执行 `notifyutil -p com.refract.rotate.config` 立即生效；`FadeEnabled` 从 NO 改为 YES 需要重启代理（`launchctl kickstart -k gui/$UID/com.refract.rotate`）。

触摸（WindowServer 里的 `touch_plugin.c`）：单指移动超过 `TapSlop`（10 pt）才开始拖动，否则松手是左键单击；按住不动 0.7 s 后松手是右键；双指滚动带惯性，双指轻点是右键；捏合发原生缩放手势（`PinchEnabled`、`PinchThreshold`、`PinchAxis`）。计时一律用 HID 事件自带的时间戳，系统卡顿不会把点按变成拖动。参数与校准在 `/Library/Preferences/com.refract.touch.plist`（须 root 所有、不可被他人写），改完 `notifyutil -p com.refract.touch.config`；`Debug` 设为 YES 时每个触点记一行日志，便于调参。

## 温控

- 现状：macOS 12 的 thermalmonitord 只有 Mac 机型的模型（"no thermal model for device"），J81 上没有持续温控；兜底只有 SoC 自己的 dietempctl（设备树 `loop-release-temp` 80 ℃）和 tempsensor 的 `alarm-temp` 100 ℃。长时间高负载会一直跑满，直到硬件保护。
- 电量计插件要的 `OSThermalNotificationCurrentLevel`（`gasgauge_compat.c`）不再恒报 Normal：先读 iOS 的 `com.apple.system.thermalstatus`，没人写时按 macOS 的 `com.apple.system.thermalpressurelevel` 换算，都没人写时仍是 Normal。上机核对：`notifyutil -g com.apple.system.thermalpressurelevel`（空闲时应为 0）。
- 实验性（默认关）：端口配置 `"ios_thermalmonitord": True` 时，`rootfs.ios_thermal` 把 iPadOS 15.8.8 自带 J81 温控模型的 thermalmonitord 整个搬来顶替 macOS 版（模型与标定都在 Apple 的二进制里）。构建时逐条检查它的依赖在 macOS 上是否存在，缺就不装。没上机验证：它直接控制 CPU/GPU 性能上限和背光上限，读不到传感器时可能保守降频。上机核对：`launchctl print system/com.apple.thermalmonitord`、`log show --last 10m --predicate 'process == "thermalmonitord"'`、`hidutil list --matching '{"PrimaryUsagePage":0xff00,"PrimaryUsage":5}'`（温度传感器）。

## 亮度、环境光、夜览

- 手动亮度：滑块经 CoreBrightness → SkyLight → IOMobileFramebuffer 写背光（`dt.backlight_force_control`）。设备树 `/backlight` 的 Lmin/Lmid/Lmax 为 4/140/400 nits。
- 亮度下限（`rootfs.autobrightness`，默认开，端口配置 `brightness_floor`）：Mac 上滑块拉到 0 背光会关掉，iPad 没有亮度键，黑屏后找不回滑块。LaunchAgent `com.refract.autobrightness`（`refract-autobrightnessd`）监听亮度变化通知，低于下限（约 4 nits，与面板 DT 的最低亮度一致：有线性亮度接口时按 `FloorNits / LmaxProduct`；没有时滑块 0.05）就拉回。代理自己刚设过亮度时也照样检查（两次拉回至少隔 0.2 秒，忽略窗口结束时再补查一次）；系统睡眠、显示器睡眠时不拉，唤醒后等 2 秒（系统恢复亮度）再补查；用户 10 秒没有任何输入时判定为系统在睡眠前变暗，不拉，等用户重新操作、再过 1 秒仍低于下限才拉回。可调：`sudo defaults write /Library/Preferences/com.refract.autobrightness FloorNits -float 4`（或 `FloorSlider`），然后 `launchctl kickstart -k gui/501/com.refract.autobrightness`。
- 自动亮度：上机日志里 WindowServer 的 `commitBrightness` 带 `ambient`/`filtered ambient` 读数，system_profiler 显示"Automatically Adjust Brightness: Yes"，CoreBrightness 自己的自动亮度可能已经在工作，**未确认**（要看环境光变化时 ambient 是否跟着变）。核对：`log stream --predicate 'process == "WindowServer" AND eventMessage CONTAINS "commitBrightness"'`，遮住/照亮屏幕上方的传感器。
- 后备的自动亮度（默认关，端口配置 `"auto_brightness": True` 或 `defaults write … Auto -bool YES`）：同一个代理按环境光（HID 0xff00/4，1 秒一笔，事件驱动）调滑块；对数照度上指数平滑（变亮 3 秒、变暗 5 秒）、±15% 迟滞，曲线 `0.15 + 0.25·log10(lux+1)` 加用户偏移（拖滑块时自动记下：只记 2 秒内有过输入、且不是代理自己设的、不是唤醒或变暗后系统恢复的变化），夹在 [下限, 1]；系统或显示器睡眠时不收环境光事件，唤醒后重新取样。CoreBrightness 的自动亮度开着时它让路；没有环境光传感器时只做下限。日志：`log show --predicate 'subsystem == "com.refract.autobrightness"'`。
- 夜览（Night Shift）：未验证。CoreBrightness 的 `CBBlueLightClient` 要求显示器支持，系统偏好设置"显示器"里有没有"夜览"标签页就是结论。

## 构建

```text
python3 refract.py --device j81 build --system macos12-1
python3 refract.py --device j81 slots rebuild macos12-1
python3 refract.py --device j81 boot --system macos12-1
```

补丁组按 `ports/j81.py` 的 `patch_groups`：`shared`、`system/macos12`、`device/j81`、`device/t7001/macos12`。

需要的 IPSW 放在 `ipsw/`：

```text
ipsw/iPad_64bit_TouchID_15.8.8_19H422_Restore.ipsw   # 原机，提供内核、DT、固件
ipsw/UniversalMac_12.6_21G115_Restore.ipsw           # macOS 用户态
```

默认启动参数（`systems/macos12.py`）：

```text
amfi_get_out_of_my_way=1 cs_enforcement_disable=1 max_task_pmem=1024 IOUSBDeviceController-configuration=standardBringup kernelmanagerd=1 ipc_control_port_options=0 vm_compressor=4
```

- 不再带 `wdt=-1`：硬件看门狗保留，内核卡死会自动复位。
- `max_task_pmem=1024`：单进程物理内存的系统级上限 1 GB，**致命**（超过立即被杀）；jetsam 表里没写上限（或写 -1）的进程都落到这个值。关键进程的 1536 MB 非致命软上限见上面"内存"一节。
- 设备记录里存了自定义值（`slots set --bootargs`、GUI）时，自定义值整体替换默认值，但 `bootargs_required` 里的必需项（`amfi_get_out_of_my_way=1`、`cs_enforcement_disable=1`、`IOUSBDeviceController-configuration=standardBringup`、`kernelmanagerd=1`、`ipc_control_port_options=0`、`vm_compressor=4`）缺了会自动补上，日志里会打出补了什么。自定义值里同一个键写了别的值（如 `vm_compressor=2`）时按用户的值，只打警告。
- 默认值改了以后，没存自定义值的系统下次 `build` 自动用新值；存了的要自己用 `slots set --bootargs` 改（必需项不用写）。
- 上机核对：`sysctl kern.bootargs`。

## 补丁要点

内核（`patches/device/t7001/macos12/kc`）：

- `kc.hw_model_identifier`：`hw.model` 报 `iPad5,3`。
- `kc.amfi_map_jit`：MAP_JIT 不再要求 iOS 的 `dynamic-codesigning`。
- `kc.multiple_jit`：一个进程可以有多个 MAP_JIT 区域（iOS 版 xnu 只许一个，第二次 `mmap(MAP_JIT)` 返回 EINVAL）。.NET 等会建多个 JIT 区域的 macOS 程序因此能启动，例如 osu!lazer 不再报 `Failed to create CoreCLR, HRESULT: 0x8007000E`。
- `kc.vm_max_address`：用户地址空间上限 63GB → 256GB（页表本身是 38-bit），`vm_map_exec` 保留表里的 GPU Carveout 384GB → 16GB；照 macOS 内核的同一张保留表和 `MACH_VM_MAX_ADDRESS` 站点改。另把建用户 map 时按内存取上限的那段改成直接取 256GB（macOS 同款）。已上机：开机正常，96GB+64GB 的大映射放得下，jsc 不需要 gigacage 补丁；nano zone 要固定高地址，38-bit 放不下，由 DSC 补丁 `nanozone` 默认不启用（等价 `MallocNanoZone=0`），不再预留也不再打印 abandoned。GPU 是否受影响待验证。
- `kc.macos_lse_emul`（`patches/lib/lse_emul.S`）：A8X 没有的指令交给内核陷入模拟，包括 LSE、CAS、RCPC2、DIT、FJCVTZS（JSC 的 JIT 运行时生成；系统库里静态的也不改写，换成 FCVTZS 在 |x| ≥ 2³¹ 时饱和，JS 会算错），以及 JIT 运行时生成的 `RETAB`、`BLRAA`、`PAC*`、`AUT*`。JIT 页用户态可写时，内核把指令原地换成原生指令。
- `kc.kext_collection_type`：已加载 kext 的集合种类报 `Primary`，kernelmanagerd 才会收这些条目。
- `kc.nand_internal_icon`：内置磁盘取 `Internal.icns`。

用户态（`patches/system/macos12/impl/rootfs`、`patches/device/t7001/macos12/impl/rootfs`）：

- `lse_tramp.py`（DSC 补丁，排在最后）：系统库里 A8X 没有的 LSE/CAS/CASP 原子指令和 FP16 的 `FCMP(E) Hn`、`FMOV Hd,#imm`，原来每条都陷入 `kc.macos_lse_emul`（约 450 ns），这里在构建时换成 `b 跳板`，跳板是原生 LDXR/STXR（LDXP/STXP、FCVT）代码，每次 5–40 ns。只处理基础库、界面、图形、音视频、网络、WebKit/JSC、Swift/SwiftUI（`WHITELIST`），不写死地址：在用户自己的缓存上找指令、做保守活跃性分析选临时寄存器（不够就保存在红区以下的栈上）、把跳板放进不属于任何节的全零区。实际换了多少处以每次构建的日志为准：`lse_tramp 放置：…` 一行分别给出 LSE/CAS/CASP 与 FP16 的"放下/找到"，并列出没放下最多的镜像；同样的数字写进 `macos-userland.json` 的 `dsc.patch_reports.lse_tramp`，任一类放下率低于 95% 时构建日志会警告（没放下的指令仍走内核模拟）。同形状的跳板除回跳外逐字相同。验证工具 `tools/lse_tramp/`：`gen.py` 生成每种形状的测试并核对构建结果与计划逐字一致；`lse_check` 对照真指令（Apple Silicon Mac）或内核模拟（A8X）比较全部寄存器、NZCV、内存，并做多线程计数/加锁/CASP 双计数；`fp16_check` 另比较 v0–v31 与 FPSR。上机实测：内核模拟占用的 CPU 时间，空闲 49% → 0.6%，打开 App 时 26% → 0.4%，网页 25% → 0.2%；`pthread_mutex` 加解锁 900 → 81 ns，`CFRetain/Release` 约 1000 → 169 ns，信号量 920 → 55 ns；控制中心 74% → 41%（单核占用）。App 自己的二进制不在缓存里，仍由内核模拟。
- `kernelmanagerd.py`：只留 bundle id → 路径的查询，与 iPadOS 的 driverkitd 并存；`IOStorageFamily.kext` 的资源保留在系统卷里。
- `akd_identity.py`：akd 对 Apple ID 服务器报 `J81AP`（弱依赖 dylib，配置在 `/private/var/db/refract-akd-identity.plist`）。
- `apsd.py`：给 apsd 插弱依赖 `refract-apsid.dylib`（见"iPad 激活栈"）。
- 其余：`mobileactivationd.py`、`securityd.py`、`biometrickit.py`、`touchid_*.py`、`oobe_keyboard.py` 等。
