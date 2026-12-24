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
| 显示与触摸 | 横屏由 SkyLight 内部合成，自动旋转只在两个横屏方向间切换并经黑场过渡（见下文“转屏与触摸”）；触摸翻译成指针、单指移动即左键拖拽（拖窗口、拉选择框、选字）、双指滚动（甩动有惯性）、长按右键、双指轻点右键、捏合缩放（原生放大手势）；落在屏幕键盘或其浮动按钮上的触摸按下即按下（可按住连发），不做长按右键 |
| Wi-Fi、蓝牙 | 蓝牙键盘配对可用 |
| 音频、摄像头 | 麦克风录音要 GUI 用户身份并授权（TCC） |
| Touch ID | 录入可用；解锁要开 `kbtoken`（双系统默认不开，此时解锁退回密码，见"Touch ID 与设备钥匙包"） |
| 睡眠与唤醒 | 睡眠后按电源键从内存唤醒，已实测 1 分钟与 5 分钟两轮 |
| 电池 | 健康状态与最大容量正常显示；充电提示音可用 |
| Apple ID | 可登录，两步验证页面是 WebKit，需要网络通畅（网络差时会卡到 30 秒超时） |
| 屏幕键盘 | `refract-osk`：标签跟随系统键盘布局，三档大小，可拖动；按下高亮、松手才发，手指可滑到别的键纠正，按住发自动重复（删除、方向键按下就发）。设置助理期间一直显示；登录窗口和锁屏自动弹出右下角的数字小键盘（不挡居中的密码框），点“全键盘”换成完整键盘，完整键盘的收起键回到数字小键盘，解锁后回到锁屏前的样子；桌面上默认收起，由菜单栏图标（右键选大小）和可拖动的浮动圆按钮开关，登录时恢复上次的开关状态（`defaults write com.refract.osk LauncherMode auto` 让圆按钮只在菜单栏用不了时出现）；默认让菜单栏常显（全屏 App 里也显示） |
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
- **先录指纹，后发令牌**：SEP 至少录过一个指纹才发解锁令牌（上机实测：首次开机还在设置助理、没录指纹时，旧版连试 60 轮全部落空，用掉 60 次预算后退出；录好指纹再重启任务立即成功）。现在 kbtoken 设口令前先用 `bioutil -c -s` 数已录入的指纹：一个都没有就常驻等待（设备包保持无口令、不扣预算，每分钟数一次），录入后马上设；数不出来时照常试。每批最多 6 轮，落空后清回无口令继续等，指纹数增加或解锁/登录通知时再试一批（两批之间至少隔 5 分钟，逐次翻倍到 1 小时）；首次设口令最多用到预算只剩 16 次，余下留给看门狗。所以首次开机后只要在"系统偏好设置 → 触控 ID"里录好指纹，不用手动重启任务。看门狗补发失败后若发现指纹已被删光，也会先停下等录入。`--status` 会显示已录入的指纹数和本次开机剩余的改口令次数。
- **锁定**：连续输错后 SEP 置锁定位（0x02/0x04/0x10/0x40/0x100），loginwindow 提示输入密码。密码解锁后 `refract-osk` 发 `com.refract.unlocked`，kbtoken 再做一次"锁上再解开"复位。这个通知谁都能发：IOConsoleUsers 明确显示锁着/未登录时不复位，两次复位至少隔 60 秒（逐次翻倍，上限 1 小时）。21G115 的会话字典里没有 `CGSSessionScreenIsLocked`，所以这层防护主要靠限速。

### 风险与默认值

- **数据静态保护形同虚设（设计如此）**：口令明文存在 `/private/var/db/refract-kbtoken`（root 600），锁屏不锁用户钥匙包，checkm8 设备的启动链又无法保护，拿到设备的人能读出 Data。
- **双系统风险（issue #34，未上机证实）**：改设备包口令（设或清）会改写 macOS 和 iPadOS 共用的 SEP 口令存储（口令槽位、NVRAM 的 `com.apple.System.sep.art` 等），iPadOS 的口令和数据可能从此失效。早先怀疑是 BAG1 被轮换，静态分析 21G115 的用户态后排除了：`KBSaveKeyBag` 只写明文 plist、不理会 roll 参数，也没有代码引用 BAG1 标签；#34 的报告也说明 BAG1 没变。反过来，在 iPadOS 里设或改口令会轮换 BAG1，macOS Data 的 `systembag.kb` 就解不开了，所以双系统下 iPadOS 也不要设口令和 Touch ID。所以：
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

### 关于 BAG1 检查

`refract-systembag` 每次开机都用 BAG1 locker 解 `Data:/keybags/systembag.kb`，并要求 locker 的 IV 等于文件里的 `_MKBIV`，所以 macOS 能正常进桌面就说明 BAG1 没变。但这**不能**说明 issue #34 的问题没有发生：#34 改坏的是 SEP 里共用的口令状态，不是 BAG1。要观察的是 SEP 的口令状态（例如 AppleKeyStore 相应选择子的返回）和 NVRAM 里 `com.apple.System.sep.art` 的变化，具体方法还没有上机确认。在那之前，双系统请保持 kbtoken 关闭。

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
## 精简后台服务与外观默认值

`rootfs.trim`（`impl/rootfs/trim.py`）。每组一个端口配置开关，写在 `ports/j81.py` 的 macos12 项里，默认全部关闭，保留完整系统；要哪项开哪项（网页「系统设置」或 `slots set`）。建议打开 `trim_software_update`：本移植只支持 21G115，装了系统更新可能起不来。每个系统还可以在记录里单独覆盖（见下文"开关"）。

| 开关 | 停掉 / 改掉什么 | 保留什么 |
| --- | --- | --- |
| `trim_software_update` | `/Library/Preferences/com.apple.SoftwareUpdate` 的 `AutomaticCheckEnabled`、`AutomaticDownload`、`AutomaticallyInstallMacOSUpdates`、`CriticalUpdateInstall`、`ConfigDataInstall` 设为 false；`com.apple.commerce` 的 `AutoUpdate` 设为 false；停 `com.apple.SoftwareUpdateNotificationManager`（更新通知与角标）；`/etc/hosts` 里加一段 `# refract-trim begin/end`，把 `swscan.apple.com`（Safari 等推荐更新的目录）和 `gdmf.apple.com`（Apple 芯片的系统更新）指向 `0.0.0.0`/`::`，手点"软件更新"也列不出更新；开关关掉后开机时整段删掉 | `softwareupdated` 不停，App Store、"软件更新"面板和手动 `softwareupdate -l` 照常可用。本移植只支持 21G115，自动装上新版本就起不来。代价：XProtect、MRT 等安全数据也不再自动更新，"软件更新"面板一直显示没有更新。不拦的话，手点装上的 Safari 更新（实测 17.6）是没改写的 arm64e 程序、不在 TrustCache 里，Safari 显示禁止符号打不开；系统更新装上就起不来。App Store 的 App 更新不受影响 |
| `trim_find_my` | 停 `com.apple.icloud.findmydeviced`、`com.apple.icloud.findmydeviced.findmydevice-user-agent`、`com.apple.findmymacd`、`com.apple.findmymacmessenger` | `fmfd`（共享位置，信息 App 也用）、`searchpartyd`/`searchpartyuseragent`（物品）不停。"查找我的 Mac"本来就开不了（`fmm-*` 被 NVRAM 钩子拦了） |
| `trim_classroom_screentime` | 停 `com.apple.studentd`（课堂）、`com.apple.ScreenTimeAgent`、`com.apple.UsageTrackingAgent` | |
| `trim_tips_gamecenter` | 停 `com.apple.tipsd`、`com.apple.gamed` | `gamecontrollerd`/`gamecontrolleragentd` 不停（蓝牙手柄要用） |
| `trim_spotlight_content` | Spotlight 隐私排除里加 `/Users` 和 `/System/Volumes/Data/Users`（改 `/System/Volumes/Data/.Spotlight-V100/VolumeConfiguration.plist` 的 `Exclusions`），用户目录里的文件不再提取内容、也搜不到 | App、系统设置、`/Applications`、`/System` 照常索引和搜索。没改 mdimporter（改系统包要破签名，也会连带影响 App 元数据） |
| `trim_siri_suggestions` | 停 `com.apple.Siri.agent`、`siriknowledged`、`siriinferenced`、`suggestd`、`reversetemplated`、`knowledge-agent`、`proactiveeventtrackerd`、`parsec-fbf`（`duetexpertd` 在 21G115 上没有程序文件，找不到就跳过）；新用户首次登录时写 `com.apple.assistant.support` 的 `Assistant Enabled`=false、`com.apple.Siri` 的 `StatusMenuVisible`=false | `assistantd`/`assistant_service` 不停：听写要用（没有实体键盘时的另一种输入），Siri 关着时它们只按需启动。`biomed`/`BiomeAgent`、`siriactionsd`（快捷指令）、`parsecd`（Spotlight、Safari 联想）、`proactived` 不停 |
| `trim_analytics_submission` | `/Library/Application Support/CrashReporter/DiagnosticMessagesHistory.plist` 的 `AutoSubmit`、`ThirdPartyDataSubmit` 设为 false | ReportCrash、`analyticsd`、`SubmitDiagInfo` 与本地日志照旧；只是不上传 |
| `visual_defaults` | 每个用户（uid ≥ 501）首次登录时播种一次：墙纸设为静态纯色图（构建时按顺序在 `/System/Library/Desktop Pictures/Solid Colors/` 里找 `Space Gray Pro.png`、`Space Gray.png`、`Stone.png`、`Black.png`，都没有就取第一张 png/jpg） | 只做一次，之后用户可以在系统偏好设置里改回，不会再被改 |
| `reduce_transparency` | 默认**关**。开时首次登录播种 `com.apple.universalaccess reduceTransparency`=true（去掉 Dock、菜单栏、侧边栏的毛玻璃，省 GPU） | 只做一次 |

做法：

- **launchd 任务**：按 Label 精确匹配（凭 macOS 12 的经验，未离线核对），或按程序路径（已在 21G115 用户态里核对存在）匹配、且 Label 在本组允许列表里（本组列出的 Label 或它的 `Label.` 子项）——共用同一个程序、Label 不认识的任务不停，构建日志里每条匹配和每条被拒的都有一行；在 `System/Library/Launch{Daemons,Agents}` 里找；开着时层里放加了 `Disabled=true` 的副本，关掉时放系统盘上的原版，安装时覆盖回原样（同 `disable_background_gpu_analysis`）。一条都没找到的只在构建日志里提示，不报错。`Disabled` 只是默认值，可以临时 `sudo launchctl enable system/<Label>`（代理用 `gui/501/<Label>`）。
- **系统级偏好与 Spotlight 排除**：在 Data 卷上，装系统时写不进去，由开机任务 `com.refract.trim`（`/usr/libexec/refract-trim`，root，开关在构建时写进脚本）做。开着的组每次开机都核对，不对就改回；第一次改之前把原值记在 `/private/var/db/refract-trim/`，组关掉后下次开机按记录恢复并删记录——只在当前值仍是 trim 写的值时恢复，用户在那之后自己改过的保留不动。Spotlight：首次开机 mds 还没建索引库时最多等 10 分钟，没有就等下次开机；改配置时先冻住 mds，改完直接结束它，再由 launchd 拉起来读新配置（不给它写回旧配置的机会）。脚本无论怎么退出（出错、被杀）都会给 mds 补一个 SIGCONT，不会让 Spotlight 一直冻着。一次开机里试 2 次都没留住，就记下 `/private/var/db/refract-trim/spotlight.failed`，7 天内开机不再去冻、杀 mds（到期或删掉这个文件再试）。日志在 `/private/var/log/refract-trim.log` 和统一日志（`refract-trim`）。
- **用户默认值**：LaunchAgent `com.refract.firstlogin-defaults`（`/usr/libexec/refract-firstlogin-defaults`）。先等本用户的设置助理结束（最多 15 分钟），面板里的选择不会盖掉这里的默认值；做完在用户域 `com.refract.firstlogin` 记一笔。墙纸用 JXA 调 `NSWorkspace setDesktopImageURL`，不走 Apple 事件，不会弹"控制 System Events"的授权。某项失败时 2 分钟后重试，同一项失败 5 次就放弃。不管开关怎么设，它都会关掉滚轮式滚动加速（`defaults write -g com.apple.scrollwheel.scaling -float -1`，同"系统偏好设置"里关掉鼠标滚动加速，下次登录生效）：触摸滚动经 macOS 的滚轮加速后，划得稍快内容就飞出去，上机用 `hidutil` 临时关掉加速后明显跟手；所以这个代理总会装。已有用户下次登录时也会播种一次。

关掉打开过的某项：`slots set <编号> --setting <开关>=false`，重建后重跑 patch-rootfs。launchd 配置立即换回原版（重启后生效）；系统级偏好和 Spotlight 排除在下次开机按记录恢复。用户级的默认值只播种一次，关掉开关不会撤回，用户自己改即可；要让某个用户重新播种：`defaults delete com.refract.firstlogin`。

设置助理与已知影响（都没上机验证）：

- launchd 的 `Disabled` 在装系统时就写进了系统卷，首次开机的设置助理里这些服务已经停着。没有改成"设置完成后再 `launchctl disable`"：那要在开机任务里按每个用户写 launchd 覆盖表（代理在 `gui/<uid>` 域），没法离线验证，出错的后果（设置助理里卡住）比现在更难排查。所以**设置助理里**：
  - "Siri"选"以后/不启用"，"屏幕使用时间"选"以后设置"；选了启用也不会崩，只是服务停着不起作用；首次登录代理会在设置助理结束后把 Siri 设回关；
  - "Apple ID"建议选"以后设置"，进了桌面再到系统偏好设置里登录。打开过 `trim_find_my`、又要在设置助理里登录 Apple ID 的，先把它关掉（登录流程会去开"查找我的 Mac"，`findmydeviced` 停着时可能报错或停在那一页；未上机验证）。
  - 设置助理卡在某一页超过几分钟：长按电源键 2 秒出关机对话框重启（refract-homed），重启要连线引导；回到 Mac 上把对应的开关关掉，重跑 patch-rootfs + build 再启动。
- 登录 iCloud 时，"查找我的 Mac"会开不了或报错（本来就开不了），登录本身应不受影响；Game Center 会登录失败，游戏里的 Game Center 功能不可用。
- 系统偏好设置的"屏幕使用时间""课堂"面板可能空白或打不开；"软件更新"面板仍能手动检查。
- `com.apple.universalaccess` 在 Mac 内核上受 TCC 保护；这里的内核是 iOS 的，预计能写，写不进时日志里有"写不进 com.apple.universalaccess"，可以在系统偏好设置的辅助功能里手动打开。减少透明度在首次登录时写入，下次登录才完全生效。
- 本项目自己的组件（kbtoken、`refract-osk` 的解锁通知、激活栈、apsd 身份）都不依赖这些服务。

上机核对（root，ssh 登录 macOS 后）：

```sh
launchctl print-disabled system | head; launchctl print system/com.apple.icloud.findmydeviced 2>&1 | head -3
launchctl print gui/501/com.apple.suggestd 2>&1 | head -3        # 应提示找不到服务或已禁用
plutil -p /System/Library/LaunchAgents/com.apple.tipsd.plist | grep Disabled
defaults read /Library/Preferences/com.apple.SoftwareUpdate; defaults read /Library/Preferences/com.apple.commerce AutoUpdate
defaults read "/Library/Application Support/CrashReporter/DiagnosticMessagesHistory"
/usr/libexec/PlistBuddy -c "Print :Exclusions" /System/Volumes/Data/.Spotlight-V100/VolumeConfiguration.plist
ls /private/var/db/refract-trim; tail -20 /private/var/log/refract-trim.log
log show --last boot --predicate 'eventMessage CONTAINS "refract-trim" OR eventMessage CONTAINS "refract-firstlogin"'
sudo -u "$(stat -f %Su /dev/console)" defaults read com.refract.firstlogin   # 用户级播种结果
mdfind -name Safari | head -3     # App 仍能搜到
```

## 开关（端口默认值与每个系统的覆盖）

上面各节的开关（`ssh_usb_only`：SSH 只听回环、要插 USB，默认关，Wi-Fi 也能用密钥连；`trim_*`、`disable_background_gpu_analysis`、`visual_defaults`、`reduce_transparency`、`ios_thermalmonitord`、`brightness_floor`、`auto_brightness`、`hardware_buttons`、`window_button_targets`）的默认值写在 `ports/j81.py` 或补丁里；每个系统的记录还可以单独覆盖（`volumes.json` 里系统的 `config.settings`），构建、patch-rootfs 时合到目标清单上（`core/target.apply_settings`）。能改哪些键由补丁声明（各补丁叶子的 `settings`，`core/patch.declared_settings`），拼错或类型不对（开关只认 true/false）直接报错。

```sh
.venv/bin/python refract.py --device j81 slots settings macos12-1            # 列出能改的开关：端口默认值 → 实际值，* 为覆盖
.venv/bin/python refract.py --device j81 slots set macos12-1 --setting trim_software_update=true --setting ssh_usb_only=true
.venv/bin/python refract.py --device j81 slots set macos12-1 --setting trim_find_my=   # 去掉覆盖，回到端口默认值
```

改了开关以后：

- 还没装的系统：照常 install 即可。
- 已装的系统：记录标上"待 patch-rootfs"（`settings_pending_rootfs`），启动包标为过期。设备上的文件要重跑 `sudo refract.py patch-rootfs --system <编号>`（只重跑声明了开关、且开关值变了的补丁：rootfs 补丁的断点里带着开关值）再 `build`（TrustCache 的指纹也带着开关值）才生效，**不用重装、不清数据**。
- 只改记录不跑 patch-rootfs 就直接 `build`/`boot`：refract 会警告。启动包按新开关重建 TrustCache，系统卷上的文件却还是旧的：开关不生效，关掉的程序（如温控、按键代理）还在盘上却不在 TrustCache 里、起不来。所以一定先 patch-rootfs。
- **蓝牙串口**：bluetoothd 的 launchd 项包了一层 `/bin/sh`，每次启动 bluetoothd 前先等 `/dev/uart.bluetooth` 出现、建软链接 `/dev/cu.BLTH`、把节点改成 root 独占（0600），再 exec bluetoothd；不再用单独的 `com.refract.bluetooth-uart` 守护进程。波特率仍是 115200，UART 睡眠仍关闭。上机核对：`ls -l /dev/uart.bluetooth /dev/cu.BLTH` 应为 `crw-------  1 root  wheel … /dev/uart.bluetooth` 和 `/dev/cu.BLTH -> /dev/uart.bluetooth`；`sudo launchctl kickstart -k system/com.apple.bluetoothd` 后蓝牙键盘仍能重连。

## 内存（2 GB）

- **后台分析**：照片/媒体分析（mediaanalysisd、photoanalysisd）因 GPU 卡死风险关闭，见 `ipados.py` 的 `disable_background_gpu_analysis`；pmset 默认值不动。

## OpenGL

- **默认软件渲染**：DSC 补丁 `gl_renderer`（libGFXShared 读不到 IOGLBundleName 时改用 AppleMetalOpenGLRenderer，让 OpenGL 借 Metal 走 GPU）在 j81 上默认不打。上机实测 Photo Booth 拍照、QuickTime 录像时 GPU 固件报 firmware-detected lockup，进程被内核拉黑终止；不打时 OpenGL 用软件渲染，慢一些但不崩。要试 GPU 渲染，在 `ports/j81.py` 的 `dsc_patches` 里取消注释那一行再构建。本节其余的 GL 垫片（`gl_window_shim`、`glvm_relay`）只在打了 `gl_renderer` 时起作用。
- 之前构建时打过 `gl_renderer` 的：增量构建只会在已打过的缓存上补打，不会撤掉已打的补丁。要去掉它，先删掉构建目录里的 `macos-userland.json`，让用户态改写层从原版整套重做，再重装 rootfs。

## 摄像头

分层仿 Mac 的 H13：DAL 插件 `AppleH6CameraInterface.plugin`（`camera_plugin.c`，跑在用摄像头的 App 里）经 XPC 找守护进程 `appleh6camerad`（`appleh6camerad.m`，借用服务名 `com.apple.appleh13camerad`），守护进程加载 iOS 15 的 `H6ISP.mediacapture`，帧以 IOSurface 发给插件。实现与构建见 `impl/rootfs/camera.py`。

- **方向**：后置传感器与前置差 180°。守护进程读 `refract-rotate` 发布的 `com.refract.display-rotation`（低 16 位是 DT 风格角度 `(360-R)%360`，与触摸插件同一换算；代理还没发布时读 DT `/chosen display-rotation`），只认两个横屏：R=90（Home 键在左，开机默认）时只转后置，R=270（Home 键在右）时只转前置；竖屏（`AllowPortrait`）沿用上一个横屏的判断，不做 90° 旋转。转屏后下一帧就按新方向出。画面不做镜像：Photo Booth、FaceTime 的预览镜像由 App 自己做，录下来的文件保持不镜像。所以后置的预览在这些 App 里也是左右反的（Mac 的 App 都当摄像头朝着用户）；存下来的文件是否镜像看 App（Photo Booth 有"编辑 → 自动翻转新项目"），插件和守护进程送出的帧本身不镜像。插件给前置报 `kCMIODevicePropertyLocationBuiltInDisplay`，后置报 `…ExternalDevice`；CMIO 没有"后置"这个位置，改不了 App 的预览镜像。上机发现两颗方向整体反了时：`sudo defaults write /Library/Preferences/com.refract.camera RotationInvert -bool YES`，下次从停止状态开流时生效。
- **拍照、录像与 OpenGL**：Photo Booth 拍照、QuickTime 录像会用到 OpenGL。上机实测 OpenGL 借 Metal 走 GPU（DSC 补丁 `gl_renderer`）时，这两个操作会让 GPU 固件报 firmware-detected lockup，进程被内核终止；不打 `gl_renderer`、让 OpenGL 用软件渲染时不会。
- **默认格式**：插件默认选不超过 1920×1080 的最大格式（同尺寸优先最高帧率不低于 30 里最低的那档），更大的格式仍可在 App 里选。要转 180° 的那颗每帧都在 CPU 上转（vImage），格式越大越费电。
- **两颗不能同时开**（A8X 的 ISP 限制）：后开的优先。被停的那颗的 App 画面冻住（插件收到 `paused`），后开的那颗没人用了，守护进程按被停那颗最后一次的格式和帧率重新开流（`resumed`），冻住的画面自动恢复；恢复失败时插件把流标成停止（`stopped`）。
- **多个 App 同时用同一颗**：格式由先开的 App 定。另一个 App 要求不同格式时，开流返回 `kCMIODevicePermissionsError`（`!hog`），不会在别人录像时改分辨率；格式相同则共享画面。帧率是整颗摄像头共用的，最后一次设置生效（按格式自身的范围夹取，上限 120）。
- **限流**：每个 App 最多 2 帧没有回执，App 卡住时守护进程对它丢帧（也不再为它做旋转），XPC 队列不会无限堆积。
- **空闲退出**：没有任何 App 连着（插件的 XPC 连接全部断开）、没有任何流、也没有任何订阅，持续 30 秒，守护进程才退出，下次有 App 访问时由 launchd 拉起（要重新初始化 ISP，第一次打开摄像头会慢一点）。有 App 开着（哪怕没开流）守护进程就一直在。插件收到连接中断后自动重连；守护进程崩溃时插件把正在运行的流重新开起来。插件初始化时守护进程不可达，会在 1、2、4…128 秒后重试。
- **调用超时**：插件发给守护进程的每个同步请求（列设备、开流、停流、改帧率）最多等 10 秒（冷启动要拉起守护进程、建 ISP 设备，所以不是 5 秒）；超时按失败返回给 App（开流失败、设备暂时不可用），App 不会卡死在 CoreMediaIO 的调用里。超时后守护进程才回的回复直接丢掉。
- **使用中信号**：任一摄像头开流/停流时发 Darwin 通知 `com.refract.camera.on` / `com.refract.camera.off`，并把 `com.refract.camera.inuse` 的状态设为 1/0。目前没有界面指示（绿灯）；`notifyutil -g com.refract.camera.inuse` 可查。守护进程异常退出时状态可能停在 1，下次启动时清零。
- **访问控制**：连接时核对 euid（root 或当前控制台用户）、App 沙盒的 `device-camera`、hardened runtime 的 `com.apple.security.device.camera`；每次开流再核对一次控制台用户（快速切换用户后原用户的 App 开不了）。TCC 授权仍由 App 侧的 CoreMediaIO/AVFoundation 做，守护进程不重复查。

上机核对：

```sh
log stream --predicate 'process == "appleh6camerad" OR subsystem == "com.apple.cmio.DAL.AppleH6CameraInterface"'
notifyutil -g com.refract.camera.inuse          # 开着摄像头时 1
notifyutil -g com.refract.display-rotation      # 状态（十进制）除以 65536 的余数：270 = R=90，90 = R=270
```
## 扬声器安全

iPadOS 用功放回采的电压/电流做扬声器保护（调音 EQ、限幅、振膜行程与温度模型）；macOS 下这套保护**不运行**，macOS 的音频驱动只能开环工作。为降低损坏喇叭的风险，`audio_controls.c` 把扬声器增益上限从出厂表值 0x16 压到 **0x10**（约 −6 dB，功率约 1/4），开机时也先把增益表压到上限。功放驱动往往比音频设备晚注册，所以压表在几个时机都会尝试，以先找到功放的那次为准（只降不升，重复执行无副作用）：设备初始化、发布或重发布控件与流，以及 HAL 给扬声器设任何控件时（coreaudiod 发现设备后会先恢复存档的音量和静音，早于应用播放）。其中最后一处若真的改了表，会立即重写功放寄存器。这几处都不能严格保证早于功放第一次上电，严格的保证需要在功放写增益的函数上另加挂钩点，目前还没有做（**未上机验证**。增益表在内核里，用户态看不到；上机时可以这样核对：开机后先不动音量，第一次外放的响度不应明显大于把音量滑块拉满时的响度）。外放时避免长时间满音量播放重低音；要大声听请用耳机（耳机走 Codec，不受影响）。真正的保护守护进程（类似 Asahi 的 speakersafetyd）排在下一轮。
## 内存（2 GB）

内核是 iPadOS 的，带 jetsam：可用内存低于水位线时按档位从低到高杀进程（Mac 的内核没有这一步，所以 macOS 自带的表放在这里不合适）。

- **jetsam 表**（`rootfs.jetsam`）：以 macOS 自带的 `com.apple.jetsamproperties.Mac.plist` 为底，只抬档位、不降。launchd 遇到两份 jetsamproperties 会报错，所以只改原来那一份。档位（0–21）：

  | 档位 | 进程 |
  | --- | --- |
  | 19 | WindowServer、hidd、watchdogd、`com.refract.trackpadd`（触摸）、`com.refract.osk` 与 `com.refract.osk-login`（桌面和登录窗口的屏幕键盘） |
  | 18 | loginwindow、configd、logd、runningboardd、coreservicesd、opendirectoryd、securityd、UserEventAgent、diskarbitrationd、fseventsd、powerd、kernelmanagerd、driverkitd、keybagd、cfprefsd、distnoted、trustd、tccd、sandboxd、`com.refract.osk-grant`、`com.refract.sshd`、`com.refract.console` |
  | 12 | coreaudiod、bluetoothd（蓝牙键盘）、airportd、mDNSResponder、oscard、`com.refract.rotate`、`com.refract.autobrightness` |
  | 11 | Dock、SystemUIServer、控制中心、通知中心、Finder（表里同时写 `com.apple.finder` 和 `com.apple.Finder`，launchd 按哪个查都一样） |
  | 1 | App（原表的默认值），以及系统设置的面板（`*.remoteservice`）和各种 ViewService |
  | 其余 | 原表的默认值（多数是 0），比 App 低，内存紧张时先被杀，用到时由 launchd 再拉起 |

  底表若是 0–210 刻度（macOS 13 起），整表按 ÷10 折回内核的 0–21。不经 launchd 起的进程（终端里跑的命令等）在内核默认档 18。
- **单进程内存上限**：表项里的键是 `Active/Inactive` × `Soft/Hard` `MemoryLimit`（MB）。Soft 不致命：超了只记一次 EXC_RESOURCE，进程照常跑，但内存紧张时 iOS 内核会先杀超了自己上限的进程（highwater，不看档位），launchd 再拉起；Hard 一超就杀。表里没写上限或写 -1 的进程落到 `max_task_pmem=1024` 这个系统级上限，**它是致命的**：超过 1 GB 立即被杀（macOS 自带的表里 WindowServer 就是 -1，在 Mac 内核上等于不限）。所以 WindowServer、hidd、loginwindow、watchdogd、`com.refract.trackpadd`、`com.refract.osk`、`com.refract.osk-login` 另写 1536 MB 的软上限（Active、Inactive 都写，去掉同一项的 Hard 键；原表更大时保留），其余进程的上限沿用原表，失控的普通进程仍在 1 GB 处被杀。
  系统设置的面板和各种 ViewService 是单独的 XPC 服务，把画面嵌进主程序窗口。原表只给它们 15 MB 软上限，一打开就超，内存紧张时最先被杀，面板变成一片白（“桌面与屏幕保护程序”用到 160 MB）；改成 300 MB，与系统设置主程序相同。已上机：和 MAP_JIT 共享的内核补丁一起装上后，面板不再变白（只改这张表时仍会，因为着色器编译服务共享的代码被代码签名检查拦下）。
  上机核对：`launchctl print system/com.apple.WindowServer | grep -i jetsam`（应为 `jetsam priority = 19` 和 `jetsam memory limit (active, soft) = 1536 MB`，没有 `hard`）、`launchctl print gui/501/com.refract.osk | grep -i jetsam`、`launchctl print system/com.apple.watchdogd | grep -i jetsam`；被杀的记录看 `log show --last 1h --predicate 'eventMessage CONTAINS "memorystatus"'`。
- **交换文件**（`vm_compressor=4` + `com.refract.swapfile-prefix`）：iOS 内核默认把交换文件建在 `/private/var/vm`（Data 卷），开机任务等 VM 卷挂上后把 `vm.swapfileprefix` 改成 `/System/Volumes/VM/swapfile`。VM 卷 2 分钟内没挂上就以非零退出，launchd 60 秒后重跑，直到设成功；本次开机还没用过交换（`vm.swapusage` 的 total 为 0）时顺手清掉上次残留的 swapfile。结果写统一日志和 `/private/var/log/refract-swap.log`。
  上机核对：`sysctl vm.swapfileprefix vm.swapusage`、`ls -l /System/Volumes/VM`、`log show --last boot --predicate 'senderImagePath CONTAINS "logger" AND eventMessage CONTAINS "swapfileprefix"'`。交换文件每个 1 GB，数量由内核限制；16 GB 机型要留意剩余空间（`df -h /System/Volumes/VM`），APFS 容器满了内核不再建新的交换文件，接着就是 jetsam 杀进程。
- **Hardware 卷**：`com.refract.hardware-volume` 改为常驻的 `refract-hwvol`，阻塞在 kqueue 的文件系统挂载/卸载事件上，diskarbitrationd 卸掉 Hardware 卷就重挂；不再每 3 秒跑一次 `mount | grep`。上机核对：`mount | grep Hardware`、`log show --predicate 'subsystem == "com.refract.hwvol"'`。

## 温控

- 现状：macOS 12 的 thermalmonitord 只有 Mac 机型的模型（"no thermal model for device"），J81 上没有持续温控；兜底只有 SoC 自己的 dietempctl（设备树 `loop-release-temp` 80 ℃）和 tempsensor 的 `alarm-temp` 100 ℃。长时间高负载会一直跑满，直到硬件保护。
- 电量计插件要的 `OSThermalNotificationCurrentLevel`（`gasgauge_compat.c`）不再恒报 Normal：先读 iOS 的 `com.apple.system.thermalstatus`，没人写时按 macOS 的 `com.apple.system.thermalpressurelevel` 换算，都没人写时仍是 Normal。上机核对：`notifyutil -g com.apple.system.thermalpressurelevel`（空闲时应为 0）。
- **j81 已开启，但目前实际什么都不装**（补丁本身默认关）：`ports/j81.py` 写了 `"ios_thermalmonitord": True`，`rootfs.ios_thermal` 想把 iPadOS 15.8.8 自带 J81 温控模型的 thermalmonitord 整个搬来顶替 macOS 版（模型与标定都在 Apple 的二进制里）。构建时逐条检查它的依赖在 macOS 上是否存在，缺就不装。21G115 上它依赖的 `Celestial`、`MobileWiFi`、`AppleBasebandManager` 三个框架都没有，所以一次真实构建的日志里是"ios_thermalmonitord：macOS 缺 …"，设备上仍是 macOS 版，**J81 现在仍然没有持续温控**。要让它真正生效，得先补上这三个依赖（移植或桩库），或者改掉 thermalmonitord 对它们的依赖，这一步还没做。下面的观察项和风险是给依赖补齐以后用的：它会直接控制 CPU/GPU 性能上限和背光上限，读不到传感器时可能保守降频。
- **开机后要看的**：
  ```sh
  pgrep -l thermalmonitord                                            # 应有一个常驻进程
  log show --last 10m --predicate 'process == "thermalmonitord"' | tail -n 30   # 不应有 dyld 报错、反复退出
  launchctl print system/com.apple.thermalmonitord | grep -E 'state|runs|last exit'
  pmset -g therm                                                       # 平时：No thermal warning level，CPU_Speed_Limit 100
  log stream --predicate 'process == "thermalmonitord"'                # 跑一会儿高负载，看压力等级与降频决定
  hidutil list --matching '{"PrimaryUsagePage":0xff00,"PrimaryUsage":5}'   # 温度传感器
  ```
  要关掉的症状：不热时也明显变慢、`CPU_Speed_Limit` 长期低于 100、亮度被压低拉不上去、thermalmonitord 反复崩溃重启；或者反过来，长时间高负载后机身烫手却从不降频（模型在 macOS 上没起作用）。
- **关掉**：`ports/j81.py` 改成 `"ios_thermalmonitord": False`，或只改这个系统的记录：`refract.py slots set <编号> --setting ios_thermalmonitord=false`；然后 `sudo refract.py patch-rootfs --system <编号>`、`sudo refract.py build --system <编号>`（TrustCache 跟着变）再启动。设备上换回 macOS 原版的 thermalmonitord 与 launchd 配置，不用重装、不清数据。
## 亮度、环境光、夜览

- 手动亮度：滑块经 CoreBrightness → SkyLight → IOMobileFramebuffer 写背光（`dt.backlight_force_control`）。设备树 `/backlight` 的 Lmin/Lmid/Lmax 为 4/140/400 nits。
- 亮度下限（`rootfs.autobrightness`，默认开，端口配置 `brightness_floor`）：Mac 上滑块拉到 0 背光会关掉，iPad 没有亮度键，黑屏后找不回滑块。LaunchAgent `com.refract.autobrightness`（`refract-autobrightnessd`）监听亮度变化通知，低于下限（约 4 nits，与面板 DT 的最低亮度一致：有线性亮度接口时按 `FloorNits / LmaxProduct`；没有时滑块 0.05）就拉回。代理自己刚设过亮度时也照样检查（两次拉回至少隔 0.2 秒，忽略窗口结束时再补查一次）；系统睡眠、显示器睡眠时不拉，唤醒后等 2 秒（系统恢复亮度）再补查；用户 10 秒没有任何输入时判定为系统在睡眠前变暗，不拉，等用户重新操作、再过 1 秒仍低于下限才拉回。可调：`sudo defaults write /Library/Preferences/com.refract.autobrightness FloorNits -float 4`（或 `FloorSlider`），然后 `launchctl kickstart -k gui/501/com.refract.autobrightness`。
- 自动亮度：上机日志里 WindowServer 的 `commitBrightness` 带 `ambient`/`filtered ambient` 读数，system_profiler 显示"Automatically Adjust Brightness: Yes"，CoreBrightness 自己的自动亮度可能已经在工作，**未确认**（要看环境光变化时 ambient 是否跟着变）。核对：`log stream --predicate 'process == "WindowServer" AND eventMessage CONTAINS "commitBrightness"'`，遮住/照亮屏幕上方的传感器。
- 后备的自动亮度（默认关，端口配置 `"auto_brightness": True` 或 `defaults write … Auto -bool YES`）：同一个代理按环境光（HID 0xff00/4，1 秒一笔，事件驱动）调滑块；对数照度上指数平滑（变亮、变暗都是 10 秒）、±15% 迟滞，曲线 `0.15 + 0.25·log10(lux+1)` 加用户偏移（拖滑块时自动记下：只记 2 秒内有过输入、且不是代理自己设的、不是唤醒或变暗后系统恢复的变化），夹在 [下限, 1]。新目标不直接跳过去，而是约 30 Hz 渐变：缓入缓出，时长按距离 1.5～3 秒；渐变途中来了新目标就从当前值、带着当前速度改道，不回旧起点；渐变的每一步都算代理自己设的，不会被学成偏移；渐变途中拖滑块（读数离开代理最近写下的值）立刻停下，以用户的值为准并记下偏移；要拉回下限、熄屏、睡眠、CoreBrightness 自动亮度打开时也停。系统或显示器睡眠时不收环境光事件，唤醒后重新取样，等 2 秒（系统恢复亮度）后用 0.8 秒的快速渐变做第一次调整。CoreBrightness 的自动亮度开着时它让路；没有环境光传感器时只做下限。日志：`log show --predicate 'subsystem == "com.refract.autobrightness"'`。
- 夜览（Night Shift）：未验证。CoreBrightness 的 `CBBlueLightClient` 要求显示器支持，系统偏好设置"显示器"里有没有"夜览"标签页就是结论。
## Home 键与电源键

按键链路：内核里的 AppleM68Buttons 驱动设备树 `/buttons`，把电源键（`hold`）报成 HID 消费类页 0x0C/0x30（Power），Home 键（`menu`）报成 0x0C/0x40（Menu），音量键报成 0x0C/0xE9、0xEA。macOS 的 HID 事件系统（WindowServer）能收到这些事件，但 macOS 不处理 Menu，按 Power 也不会睡眠。`rootfs.hardware_buttons` 装了 LaunchAgent `com.refract.homed`（`/usr/libexec/refract-homed`），LoginWindow 会话和 Aqua 会话里各跑一个。它只监听这两个键，不拦截事件，所以按键唤醒和 Touch ID 解锁照常工作。两个会话里只有占着控制台的那个会动作。没有按键时它不占 CPU：不轮询，也不开定时器。

- **Home 键**：只在桌面上起作用，条件是已登录、没锁屏、没开屏保、设置助理已完成、屏幕亮着。单击显示桌面，再按一次恢复窗口；松开后要等 0.3 秒确认不是双击才动作。双击打开调度中心。按住 0.6 秒打开启动台，到时间就动作，不用松手。在登录窗口、锁屏界面、设置助理里，或者屏幕熄灭时，按 Home 只会唤醒屏幕，和以前一样。
- **电源键**：短按（松手时不到 1 秒）先锁屏再睡眠。在登录窗口、锁屏界面和设置助理里短按会直接睡眠。按住 2 秒弹出"重新启动/睡眠/关机"对话框，从不直接关机。按住 1–2 秒之间松手不做任何事。屏幕熄灭或系统睡眠时按电源键只唤醒；唤醒后 1.5 秒内的按键也不算。macOS 自己对这一下有反应时（已经开始睡眠），代理不再重复。Home 和电源键一起按时，两个键各自的动作都不做（桌面上改为截屏，见下一条）。
- **截屏**：在桌面上同时按 Home 键和电源键，和 iPad 一样截屏。实现方式是发 ⌘⇧3，截图存到桌面，有快门声和缩略图；两个键各自的单击动作不会执行。偏好 `com.refract.homebutton ComboScreenshot`（默认 YES）。
- **关机或重新启动后**，必须从 Mac 重新连线引导一次才能回到 macOS（iPad 单独开机进的是 iPadOS）。睡眠依赖 NVRAM 一条的修复（`hk_nvram_perm` 防止 common 分区被写满，否则睡眠时 `capturing sleep ART` panic）。
- 授权：二进制在信任缓存里，签名带 `com.apple.private.hid.client.event-monitor`，以及 `com.apple.private.tcc.allow` = 输入监控（ListenEvent）、PostEvent（后备快捷键用）、AppleEvents（给 loginwindow 发关机对话框和睡眠），不会弹窗。
- 偏好每次按下时读取，改完立即生效。写入方式：`defaults write <域> <键> <值>`；全局设置用 `sudo defaults write /Library/Preferences/<域> …`。时长要用 `-float` 写入，无效值按默认值处理并记日志：

  | 域 | 键（默认值） |
  | --- | --- |
  | `com.refract.homebutton` | `Enabled`（YES）、`SingleAction`（`showdesktop`）、`DoubleAction`（`missioncontrol`）、`LongAction`（`launchpad`）、`DoubleWindow`（0.3，0.15–1.0）、`LongPress`（0.6，0.3–3.0）、`Debug`（NO，设为 YES 时每次按键记一条日志）。动作可选 `showdesktop`、`missioncontrol`、`appwindows`、`launchpad`、`none`；`DoubleAction` 设为 `none` 时单击松手立即动作 |
  | `com.refract.powerbutton` | `Enabled`（YES）、`ShortAction`（`sleep`，可选 `sleep`、`lock`、`none`）、`LongAction`（`dialog`，可选 `dialog`、`none`）、`LongPress`（2.0，1.0–10.0）、`ShortMax`（1.0，0.2–`LongPress`） |

- 端口配置里写 `"hardware_buttons": False` 可以不装（重装 rootfs 时删掉旧代理）。
- 上机核对：

```sh
/usr/libexec/refract-homed --list            # 带 * 的一行是 AppleM68Buttons，应能在 HID 事件系统里找到
defaults write com.refract.homebutton Debug -bool YES
log stream --predicate 'subsystem == "com.refract.homed"'   # 按 Home 应记"页 0xc 用途 0x40"，电源键记"用途 0x30"
launchctl print gui/$UID/com.refract.homed | grep -E 'state|pid'
```
## 转屏与触摸

自动旋转默认只在两个横屏方向之间切换，竖着拿时保持当前横屏方向；转屏时整屏先淡入黑色（180 ms），在黑屏下由 SkyLight 重配置显示器，等新角度发布（重配置结束后 0.25 s，屏幕键盘与各应用已重新布局）再淡出（250 ms），视频等内容在黑色下照常播放。开始变黑时就发布"转屏中"，变暗期间的点按会被丢弃；整个黑屏阶段最长 2.4 s，到期无论 SkyLight 是否完成都会恢复画面。锁屏界面上遮罩放进锁屏层级的空间，放不进去时直接切换。"减少动态效果"打开时淡入淡出缩短到 80/120 ms；系统 1 分钟平均负载超过 CPU 核数的 2 倍时缩短到 100/140 ms。淡入淡出由 Core Animation 驱动（动黑色图层的不透明度），不依赖 `refract-rotate` 主线程逐帧推进；遮罩窗口不声明为不透明，不会让下面的窗口变成"被遮挡"。

偏好在 `com.refract.rotate` 域（用户域优先；全局用 `sudo defaults write /Library/Preferences/com.refract.rotate …`）：`AllowPortrait`（默认 NO，设为 YES 后四个方向都转）、`FadeEnabled`（默认 YES）、`FadeOutMs`（默认 180，0–400）、`FadeInMs`（默认 250，0–1000）。数值要用 `-int` 写入，无效值按默认值处理。改完执行 `notifyutil -p com.refract.rotate.config` 立即生效；`FadeEnabled` 从 NO 改为 YES 需要重启代理（`launchctl kickstart -k gui/$UID/com.refract.rotate`）。

触摸（WindowServer 里的 `touch_plugin.c`）：单指落下时指针移到手指处，单指当鼠标用：移动即左键拖拽，从按下的位置开始（拖窗口、在桌面上拉选择框、选字、拖文件）；没有移动就松手是左键单击，按住不动超过 `LongPress`（0.7 s）再松手是右键（`LongPressRightClick` 可关）。滚动用双指：双指平移是带阶段的精确滚动，内容跟着手指走，甩动有惯性；双指轻点是右键；捏合发 macOS 原生的放大（magnify）手势，和触控板捏合一样（`PinchEnabled`、`PinchThreshold`、`PinchAxis`）。滚动增益是 `ScrollSpeed`（默认 0.1，范围 0.01–8，像鼠标的 DPI：手指移动 1 pt 发出的滚动量）。理论上 1 就是内容贴着手指走，但 21G115 上机实测 1 时手指划一点内容就走很远，0.25 仍偏快，应用那一层还有放大，原因没查清，所以默认取 0.1。惯性只在抬手时手指速度超过 `MomentumMinVelocity`（默认 300 pt/s，按手指速度算，不随 `ScrollSpeed` 变）时才有。macOS 还会把滚动当滚轮再加速一次，划得稍快内容就飞出去；关掉滚轮式滚动加速后跟手得多：`defaults write -g com.apple.scrollwheel.scaling -float -1`，下次登录生效。方向默认是内容跟着手指走，并按"自然滚动"偏好补偿，上机方向反了时把 `ScrollInvert` 设为 YES。`OneFingerScroll` 设为 YES 时改成另一套单指手势：在 `HoldToDragDelay`（0.4 s）之内移动超过 `TapSlop`（10 pt）是滚动，先按住不动满 0.4 s 再移动才是左键拖拽，从屏幕边缘握持带（`EdgeBand`）落下的单指移动不滚动；上机时"按住再拖"不够可靠，拉选择框、拖窗口常被滚动吃掉，所以默认关。`HoldToDrag` 大于 0 时不动按住即按左键。计时一律用 HID 事件自带的时间戳，系统卡顿不会把点按变成拖动。参数与校准在 `/Library/Preferences/com.refract.touch.plist`（须 root 所有、不可被他人写），改完 `notifyutil -p com.refract.touch.config`；`Debug` 设为 YES 时每个触点记一行日志，便于调参。

触摸方向以 WindowServer 自己的 Core Animation 显示方向为准（`CAWindowServerDisplay` 的 `orientation`），插件在自己的后台队列里读，读到的值同时发布给 `refract-rotate`（`com.refract.display-rotation.actual`）。这些 CA 方法没有文档说明可以跨线程调用，插件做了这些防护：显示器列表（`displays`）只在"安静期"枚举，也就是 `refract-rotate` 没有置"转屏中"、插件启动和代理上一次发布都已过去 1 s 以上，枚举时先复制一份再遍历；枚举到的显示对象 retain 住缓存起来，转屏中和刚发布过时只读这个对象的方向，不碰列表。读取没有改到 WindowServer 主队列上做，因为没有核实过它的主线程总会处理主队列。代理发布同一角度、又没有置"转屏中"时（代理重启、兜底核对、唤醒后角度没变），插件不再当作转屏，进行中的拖动、滚动不会被打断。

如果怀疑 WindowServer 崩溃与读方向有关，在 plist 里把 `UseWindowServerOrientation` 设为 NO（默认 YES），再执行 `notifyutil -p com.refract.touch.config`。之后插件不再调用任何 CA 方法，触摸改用 `refract-rotate` 发布的角度（代理自己退回 `CGDisplayRotation`），不用重新构建。缺点是新会话按用户显示偏好重配置时，`CGDisplayRotation` 偶尔会读错（见 `rotate.c` 开头的说明）。核对：`log show --last 5m --predicate 'subsystem == "com.refract.touch"' | grep -E 'WindowServer 屏幕方向|UseWindowServerOrientation'`。

插件用到的 `IOHIDEvent*` 函数都是私有导出，全部在载入时用 dlsym 解析，不做强导入。核心函数缺了任何一个，插件就不做代理，直接交出原生插件；可选的（阶段、事件标志）缺了只关掉对应功能，并记一行日志。

### Refract.app（设备上的设置）

`rootfs.settings_app`（开关 `settings_app`，默认开）在系统卷装 `/System/Applications/Refract.app` 和按需启动的 root 助手 `/usr/libexec/refract-settingsd`（`com.refract.settings`，空闲 20 秒退出）。首页两张卡片“平板”“电脑”一次设好一组值，其余各页改的就是本文列出的偏好：屏幕键盘、触摸、Home 键与电源键、旋转、熄屏时间、SSH。“状态”页显示内存、交换、处理器、GPU、温度、电池的实时读数，并能导出去掉用户名、地址、编号的诊断文本。“关于”页可以全部恢复成第一次打开时的样子（SSH 除外）。源码在 `tools/refract_app`，翻译在 `strings/*.strings`（键是英文原文，`core/test_settings_app.py` 检查各语言齐全）。

助手只收白名单里的键和取值，只应答占着控制台的管理员；改 SSH 每次都要输管理员密码。SSH 的选择写在 `/usr/local/etc/refract/ssh-mode`（`all`、`usb`、`off`），`sshd.sh` 启动时读；`off` 时另外停用 `com.refract.sshd`，要在 App 里或 ramdisk 上才能重新打开。

命令行：`Refract.app/Contents/MacOS/Refract --read`、`--set touch.ScrollSpeed 0.15`、`--profile tablet`、`--restore`、`--diagnostic`；`--capture 目录 [宽 高] -AppleLanguages "(de)"` 不开窗口把各页画成 PNG，并报告放不下的文字和要滚动的页。

屏幕键盘相关偏好（`com.refract.osk`，改完 `notifyutil -p com.refract.osk.config`）：`PasswordKeyboard` = `full`（默认，登录窗口和锁屏用贴底边的全键盘）或 `pad`（数字小键盘）；登录窗口读 `/Library/Preferences` 里的那份。`ButtonDrag` = `move`（默认）或 `scroll`（浮动按钮当摇杆滚动最前面的窗口，先按住 0.45 秒再拖是挪位置），`ButtonScrollSpeed` 调倍率。挪动按钮时屏幕下方出现 ✕，拖上去就藏起按钮（`LauncherMode` = `menubar`），从菜单栏图标打开键盘，右键菜单里可以叫回来。

### 窗口按钮触摸放大

窗口左上角的关闭、最小化、缩放三个按钮直径只有十几 pt，手指很难点准。`rootfs.winbuttons`（`impl/rootfs/winbuttons.{m,py}`，端口配置 `window_button_targets`，默认开）装一个 LaunchAgent `com.refract.winbuttons`（`/usr/libexec/refract-winbuttons`，只在 Aqua 会话），用辅助功能 API 取**前台应用焦点窗口**这三个按钮的外接矩形，经 Darwin 通知 `com.refract.winbuttons` 发给触摸插件，插件把落在附近的点按吸到按钮上。按钮外观不变。吸附范围是按钮外接框向四周各外扩 `SnapRadius`（默认 8 pt，量到框的边），框下方更远处的工具栏、标签页不受影响。框在手指落下前必须已经 0.1 s 没变过，刚切换前台应用、刚移动窗口时这一下照原样点，不吸附。

- 发布格式同屏幕键盘区域：64 位状态 `x<<48 | y<<32 | 宽<<16 | 高`，主屏上的归一化坐标 × 65535，左上角原点、界面当前方向；0 表示没有。AX 坐标本来就是以主屏左上角为原点、y 向下的点坐标，换成 AppKit 坐标后用与 `refract-osk` 相同的打包和外扩取整。
- 发 0 的情况：窗口没有这些按钮（无边框窗口）、全屏、已最小化、外接矩形大于 200 × 60 pt、前台是本项目自己的进程（`/usr/libexec/refract-*`）、转屏中（`com.refract.display-rotation` 的位 17）及转屏后屏幕尺寸还没跟上、锁屏、本会话不在控制台（快速用户切换），以及退出时。
- 事件驱动，空闲时不唤醒：前台应用切换、焦点窗口/主窗口变化、窗口移动/缩放/最小化/关闭、屏幕重配置、转屏、锁屏/解锁时才更新。拖动窗口时 50 ms 内的通知合并成一次，只取窗口位置、把按钮矩形平移过去。
- 授权：需要辅助功能权限。程序在 TrustCache 里，签名带 `com.apple.private.tcc.allow = [kTCCServiceAccessibility]`，预期不弹窗、不出现在"辅助功能"列表里也能用（**未上机验证**）。没有授权时日志里有一条"没有辅助功能授权"，只发 0；这时可以在系统偏好设置 → 安全性与隐私 → 隐私 → 辅助功能里加入 `/usr/libexec/refract-winbuttons`（文件选择框里按 ⌘⇧G 输入路径），授权变化后代理自己会重新检查。
- 关闭：`defaults write com.refract.winbuttons Enabled -bool NO`，然后 `notifyutil -p com.refract.winbuttons.config`，代理清掉位置并退出；恢复：`defaults delete com.refract.winbuttons Enabled` 后 `launchctl kickstart gui/$UID/com.refract.winbuttons`。全部用户都关：用 `sudo defaults write /Library/Preferences/com.refract.winbuttons …`。不装这个代理：端口配置 `"window_button_targets": False`，重建后重装 rootfs 补丁。

上机核对（没上机前以下均为预期）：

```sh
launchctl print gui/$UID/com.refract.winbuttons | grep -E 'state|pid'
log show --last 10m --predicate 'subsystem == "com.refract.winbuttons"'   # 应有"已启动，辅助功能已授权"
notifyutil -g com.refract.winbuttons      # 前台是 Finder 窗口时应为非 0；切到桌面（没有窗口）后为 0
notifyutil -w com.refract.winbuttons      # 拖动窗口时持续打印；松手后停止，空闲时不再打印
```

把值拆回四个数核对位置：`v=$(notifyutil -g com.refract.winbuttons | awk '{print $NF}'); for s in 48 32 16 0; do echo $(( (v >> s) & 65535 )); done`，每个数 ÷ 65535 × 屏幕点数（"关于本机 → 显示器"的分辨率，横向乘宽、纵向乘高）应约等于三个按钮在屏幕上的左、上、宽、高。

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

SSH ramdisk（安装、删除系统时用）：生成镜像时 dropbear 换成包装脚本（`-E`，日志写 stderr 再丢进 `/dev/null`），`-v` 控制台不再每秒刷 `failed lookup … requestor = dropbear`；只有确认 dropbear 支持 `-E` 才换。代价是 dropbear 自己的报错也看不到：SSH 连不上要排查时，把 `state/j81/sshramdisk` 改名挪开，设 `REFRACT_RAMDISK_QUIET=0` 再引导一次 ramdisk（按原样重新生成，日志照旧走 syslog/控制台）。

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
