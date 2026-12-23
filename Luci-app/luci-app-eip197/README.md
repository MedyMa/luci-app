# MTK EIP-197

## r27 · MT7988 的两条卸载路径

TLS 记录沿用现有应用策略、kTLS 和 EIP‑197。IPsec ESP 沿用 Linux XFRM 与 MTK Inline，要求驱动接受对应的设备、方向、算法和 SA。应用只读已有接口，不下发 SA，不切换 PPE、密钥或 DMA 所有权。AN7581 的 SOE、EIP93 和性能数据不能作为 R4 的接口或基准。

诊断详情按方向汇总 `mtk_crypto/xfrm_params`。只统计已配置 SA 的主机提交与交付，待更新项仅计数量。删除或重建 SA 后读数可以下降。主机计数不代表硬件完成、线上字节或对端收到的有效载荷。缺测、格式异常和驱动代次变化时省略该组。全机吞吐曲线和模式控制沿用原接口。

核验 IPsec 时应在隔离链路分别检查双向 SA、对端内容、ESP 错误和同吞吐 CPU 成本。核验 TLS 时单独核对记录完成、回退与认证错误。两个测试都不能用注册成功或单向提交代替接收证据。

## r16 状态与读数

- **已保存**读取配置文件中的模式和发送偏好，不包含尚未提交的 UCI 编辑。**当前**是驱动回读。**策略文件**说明运行时发布了哪项策略。下拉框中的选择在应用前不会改变设备。
- **未加载**时没有驱动读数。**硬件就绪**表示自检状态正常。**硬件待命**需要两个有效样本、速率为零且没有待处理请求。**硬件有吞吐**表示全机共享计数在这一段时间内增加。即使选择软件模式，也可能有其他调用方使用硬件。
- 核心进程提示只核对进程名，读不到或无法完整判断时显示未知。进程存在、策略已发布、接口已注册都无法证明某个应用或连接用到了硬件。发送策略影响新建连接，已建立的连接不会因此切换。
- 在「诊断详情」查看全机累计值。0 是真实零值，— 是缺测。自动回退已包含在软件成功中，不能据此判断当前连接。专用 TX、RX、Lookaside 不能相加，也不能用来推算某个应用的流量。
- 速率用同一驱动代次和模式下的相邻单调样本计算，时间间隔须在 0.5 到 10 秒之间。回退的计数不补差。刷新失败时当前读数留空，可展开上次有效快照查看本页的历史读数和浏览器本地接收时间。恢复后自动重新采样。
- 若设置与回读不一致，先核对保存状态、是否检测到核心进程、驱动自检与日志。队列繁忙、隔离和超时需结合后续增量判断。不要为刷新读数重新加载驱动或重复切换模式。
- 普通包升级保留用户配置。若包管理器生成 /etc/config/eip197.apk-new，先核对差异，不要直接替换活动配置。回退后若浏览器仍显示新版页面，请重新加载页面。

打开 LuCI → MTK → EIP-197。安装插件和刷新状态均不会主动加载 EIP。
需要配套的 MT7988A 内核、PCE、HNAT、DDK、EIP 固件及支持受管接口的
crypto-eip-inline。首次选择硬件优先并确认后按需加载。通过自检并应用后写入 `/etc/config/eip197`。
r26 起，S96 通过 procd 在后台请求一次恢复。其他启动任务可继续进行，恢复前建立的连接沿用原路径。
备份端和目标端均使用 r26 或更新版本时，默认备份会保留已有的 `/etc/eip197.loading`。
自动加载后必须完成模式回读和自检才能清除标记。旧备份缺少该标记时无法还原历史加载失败信息。
全新安装保留软件模式。r8 仅有临时状态，升级插件后需重新应用一次偏好。
若自动加载期间意外断电，下一次启动暂停自动加载，请核对日志并在页面重新应用模式。
手动执行 `/etc/init.d/eip197 boot` 同样受该标记保护，只提交后台请求。请在页面核对实际结果。
原有模块已经加载但没有受管接口时只能查看状态。不要热卸载网络驱动。
自检失败或模块加载失败后请检查内核日志，切勿在无人值守时尝试。
驱动加载可能中断通信，软件回退无法处理内核崩溃、启动失败或硬件总线锁死。

## 生效范围

调用方须使用 AF_ALG 的 aead 类型和名称 `mtk-managed-gcm`。
算法使用 16、24 或 32 字节密钥、唯一 12 字节 IV、16 字节认证标签，
最多 1024 字节关联数据和 1 到 16384 字节载荷。请求队列有上限。
普通 gcm(aes)、原有纯硬件 crypto-eip-gcm-aes 及 IPsec XFRM 不经过模式开关。
未适配的代理应用不会自动加速。硬件自检使用独立已知答案向量。
设备故障、超时隔离和复位时，受管请求从原始输入在同步软件 GCM 上重算。
认证失败不会重试或发布明文。软件不可用、资源不足或队列拒绝仍会返回错误。
软件模式仅改变受管请求，已提交的硬件请求可以继续完成。

## 计数范围

硬件成功量合并受管和纯硬件专用环请求，排除自检、软件和 IPsec。
r12 在前台每秒通过只读的 luci.eip197.rates 请求专用环累计有效载荷字节，收到后按设备单调时钟间隔计算速率。
完整诊断保持每 3 秒一次。慢回复不会覆盖同一驱动实例和模式下较新的计数。页面隐藏后暂停轮询，
返回时立即获取状态，长时间中断后补取历史。设备负载和网络会影响实际到达时间。
r11 由 mtk-rate-history 每 3 秒在内存保留最近一分钟的专用环累计计数。首次状态请求同时载入历史。
按驱动实例、模式、单调时钟和收发计数核验样本。间隔超过 10 秒不连线，设备重启或计数重置时重新取基线。
采样服务不可用时仍可在标签页内采样。页面不启动驱动。
软件成功包含自动回退，不能再次累加。IPsec SA 数来自可选的 debugfs。
r13 与 DPDK r54 均按完整的 Inline XFRM 记录统计已配置和待更新 SA。
只有驱动已加载、读取成功且格式有效时才返回 sa_valid=true。有效空表显示 0 / 0。
缺测、超过 64 KiB、截断、未知格式、旧 RPC 或状态读取失败时显示破折号。Lookaside 活动独立统计。

## Trojan TCP

需使用带 MTK 发送策略补丁的 sing-box；kTLS 另需 kmod-tls。切换非原生策略时，
LuCI 仅检查运行中的 sing-box；未运行时才检查标准安装路径。多个核心必须全部
匹配。检测依据为策略路径和补丁专用日志标记，不是签名校验或硬件执行证明。
通用版不会读取策略。发送策略独立保存，开机复核核心和驱动后生效，页面显示运行时策略，仅影响新建连接；
更换核心后请重新确认兼容性。系统会话计数也包含其他程序。
原生为默认值。批量发送仅合并已经就绪的缓冲区。kTLS 模式保留 Go 握手和接收，
仅尝试接管 TCP 上的 TLS 1.3 AES-GCM 发送。使用其他传输、复用、显式
kernel 配置时遵循原有配置。握手后不能切换时保留用户态加密，不重放请求。

新版 MTK 补丁在 EIP 优先策略下支持 record_fragment 和指向 direct 的 detour，
可以同时使用。保留 sing-box 原有的解析、拨号、路由标记和 ClientHello 分片。
握手完成后检查实际出口类型，确认读写两侧都允许直接使用同一条 TCP 连接。
不按出口名称猜测类型，不展开代理链或选择器，不接管 TCP 分包功能 fragment。
未选择 EIP 优先时，这两类连接沿用原有发送路径。更换核心前已建立的连接不变。
验证时核对同一会话的 kTLS 日志、专用 TLS 硬件完成增量和对端内容。
硬件字节包含协议开销。1.14.9 和 1.14.10 完整版的构建检查覆盖收发标记。
「检查核心」的 TCP 收发项按每个 sing-box 文件单独核对策略、TX 和 RX 三个标记。
仅含发送标记的旧核心在应用 EIP 优先时提示缺少 TCP 接收标记，原有发送和软件回退仍可用。
旧版后端不提供成对结果时显示「未核实」。普通 TCP 收发不依赖可选的 WS 或 gRPC Lite 接收扩展。

核对实际活动时，在「诊断详情」分别看专用 TX 和 RX 的全机硬件、软件完成增量。
两次状态读取需属于同一驱动代次和模式，首次读取、缺测、计数倒退或采样中断时显示横线。
只有通用 kTLS 接管发送时，接收仍可由 Go 处理。两者都可能没有专用 TLS 计数。
要归因到 PassWall，需在隔离环境排除其他 TLS 流量，分别用新连接上传、下载并核对两端内容。

EIP 优先策略下，Go 先读完握手时缓存的 TLS 记录，再尝试在记录边界启用接收。
旧内核或无法启用时继续使用 Go 接收。已启用内核接收的连接遇到 KeyUpdate
会关闭，6.6 和 6.12 无法在原套接字上更新接收密钥。
读取 /sys/module/crypto_eip_inline/parameters/tls_rx_stats 可依次取得注册状态、
硬件完成数、解密字节、软件完成数、硬件忙次数、同步调用次数和认证错误数。
计数覆盖全机，忙次数与软件完成可能重叠。认证失败时丢弃记录，禁止用软件重试。
内核接收只在配套固件上启用，地址、连接和分流继续使用原节点配置。
6.6 和 6.12 不支持发送密钥更新，对端要求更新发送密钥时关闭该连接。
硬件优先须先确认加载配套驱动并自检成功。专用接口支持 16384 字节和 1 字节内层类型。
切回 Go 仅作用于新连接，现有受管硬件请求可通过顶部软件模式切回 CPU。

在硬件吞吐、加速模式和各应用的 ⓘ 上悬停或点按，可查看最近接收时间、驱动读数及保存的策略。

## 升级核验

下方测试脚本随独立验证资料保留。将 TEST_DIR 设为已解压的 eip/tests 目录。

本目录的 `sing-box/mtk-trojan.mk` 和 `sing-box/mtk-trojan.patch` 是固件及 SDK
共用的构建文件。二者随源码维护，更新时需一起核对。安装 LuCI 应用不会改写在用核心。

完整 Filogic 固件通过构建钩子检查已审核的 sing-box 版本、补丁位置和产物收发标记。
这些检查不覆盖在 PassWall 内独立更新、手工替换或安装其他源的二进制文件。
核心或 Go 工具链更新时，在替换运行版本前使用候选包核验 TLS 收发、分片、direct 转接、
软件回退和内容一致性。保留已通过的版本用于回退。单凭版本号或策略文件不能证明硬件已接管。
同一版本可由不同工具链、编译选项和补丁构建。生产环境用实际运行进程及收发完成量复核。

## BPI-R4（MT7990）与 PassWall

仓库示例 `defconfig/mt7988_mt7990.config` 默认不选 SDK、PassWall 和 sing-box。选包以固件构建实际使用的 defconfig 为准。
BPI-R4 Wi-Fi 7 的 `immortalwrt/MTK/defconfig` 采用 filogic_a73，当前未选择 WebSocket 和 gRPC Lite 接收扩展。
普通 filogic 的 BPI-R4 在同时选中 PassWall、EIP-197 和完整版 sing-box 时，会将 1.12.25 配方锁定至 1.14.10，并核验源码 SHA-256。
不需要改写 feeds。请勿在 PassWall 内单独更新为未打补丁的核心。

1. 在 PassWall 选择 sing-box 类型的 Trojan 节点，使用 `/usr/bin/sing-box`，关闭多路复用。
2. 在 LuCI 的 MTK → EIP-197 选择硬件优先，首次加载前确认有本地恢复手段。自检通过后在「应用加速 → PassWall → Trojan」选择「EIP-197 优先」并应用。
3. 新建连接并检查下表。调试日志中的 installed=true 代表内核接受了接收设置。对比传输前后的 TLS 硬件完成记录与字节，同时检查认证失败数和传输内容。计数覆盖全机。
4. 恢复时先选择「Go 原生」，再按需切回「软件模式」。连接池中的现有会话可能持续到断开。

| Trojan 传输 | 尝试交给 EIP-197 的方向 | 附加条件 |
| --- | --- | --- |
| TCP | 发送和接收 | 标准 TLS 或 uTLS，可使用 direct 转接和 record_fragment |
| WebSocket | 仅接收 | 标准 TLS，无 Early Data，ALPN 为空或 http/1.1 |
| gRPC Lite | 仅接收 | 标准 TLS，ALPN 为 h2，不能编入 with_grpc |

三者均要求 TLS 1.3 AES-GCM。WS 和 gRPC Lite 需校验证书并启用 SNI，关闭 uTLS、ECH、Reality、分片和手动 kTLS。
r18 允许 PassWall 在未启用 Early Data 时写入默认的 Sec-WebSocket-Protocol 头名称。启用 Early Data 或使用其他头名称仍走 Go。
PassWall 自动添加 direct 转接时，只有「EIP-197 优先」尝试接管。仅选 kTLS TX 或批量发送时沿用 Go。
如果在软件模式下重启，恢复硬件优先后请重新应用 EIP-197 优先。页面提示的核心标记仅供核对构建能力。
PassWall 未指定 network 时，单独的 TCP 连接池允许两种传输尝试接管接收。UDP 继续使用原有通道。
对 detour 检查实际出口类型，代理链和选择器不会接管。握手后仍有缓冲数据时保留 Go 接收。
调试日志标记为 `MTK-WS-RX/2` 和 `MTK-GRPCLite-RX/1`。以下命令可单独关闭两项实验功能。
```sh
make package/feeds/packages/sing-box/compile MTK_TROJAN_WS_RX=n MTK_TROJAN_GRPC_RX=n
```

### BPI-R4 MT7990 可选构建配置

普通 filogic 的 BPI-R4 可以在原配置上叠加 PassWall、完整版 sing-box 和 SDK。以下命令在仓库根目录运行，先保存已有的自定义 .config。片段本身不能作为整份设备配置使用。

```sh
./scripts/feeds update -a
./scripts/feeds install -a
./scripts/kconfig.pl + defconfig/mt7988_mt7990.config defconfig/mt7988_mt7990-passwall.fragment > .config
make defconfig
make -j8
```

默认保留软件模式。首次装载驱动仍需在 LuCI 确认。上游 r18 的三条 Trojan 路径已包含在内，使用新版 LuCI 时无需再叠加旧补丁。

### 两轮 ARM64 回环性能模拟

测试使用 Linux、Python 3、OpenSSL、qemu-aarch64-static 和已启用的用户命名空间。以普通用户运行，将 CORE 指向配套 ARM64 可执行文件。测试在临时目录中生成短期证书，使用本机回环和独立的策略文件，不修改主机的路由、内核或服务。

```sh
CORE=$(pwd)/sing-box
TEST="$TEST_DIR"/bench-passwall-arm64.py
unshare -Ur python3 "$TEST" "$CORE" --round 1 > round1.csv &&
unshare -Ur python3 "$TEST" "$CORE" --round 2 > round2.csv
```

每轮使用新的 sing-box 进程和随机数据。模拟 PassWall 的 direct 转接与默认 WS 头，比较 Go 原生和 EIP 优先。第二轮反转模式、传输和收发顺序。单连接、四连接均先预热，每连接每方向默认传输 24 次 1 MiB，并逐次校验 SHA-256。U 为上传，D 为下载。每轮应正常退出并生成 24 行结果，不能只根据 CSV 行数判断是否通过。

Mbps 为已校验应用数据量除以墙钟时间，包含每次请求的往返和校验开销。p95_ms 来自同路径上独立连接的一字节回显，包含调度延迟。cpu_s_per_GB 按十进制 GB 计算 QEMU 进程消耗的 CPU 秒数，包含代理两端及模拟开销。没有 MT7988 驱动时只能验证策略分支和软件回退，不能从这些数字推断硬件性能。实机仍需核对专用 TX 和 RX 硬件完成量及错误计数。

## r24 · PassWall 的 VLESS Vision

普通 filogic BPI-R4 的 PassWall 配置默认编入 Vision 支持，运行时默认关闭外层加速。
仅适配本仓库的完整版 sing-box 1.14.10 和锁定的 sing-vmess 版本。构建时在软件包目录内创建私有副本，保留共享 Go 缓存原样。
可用 `MTK_VISION=n` 关闭编译选项。此项仅适用 sing-box。OpenClash 配套核心的选项见下节。

1. 在 PassWall 选择 sing-box、VLESS、TCP、`xtls-rprx-vision`。使用已验证的标准 TLS、uTLS 或 REALITY，保持证书或 REALITY 身份验证。允许无转接或实际出口为 direct。关闭复用、传输封装、手动 kTLS、分片、伪装和 ECH。
2. 在 LuCI 的 MTK → EIP-197 查看「检查核心」返回的 Vision 标记数量。硬件优先通过自检后，在「应用加速 → PassWall → Vision」选择「仅接收」或「接收和发送」。每次应用只影响新连接。切至软件模式会暂停新接管，保留已保存选择。恢复硬件优先后需重新应用 Vision，或在硬件模式启动时恢复。
3. 观察新连接。只有收到 PaddingEnd、用 Go 继续接收至少 16 KiB、缓冲区排空并匹配 TLS 1.3 AES-GCM，才尝试使用配套内核的接收接口。发送需要先成功接管接收，在本方向填充结束后的下一次外层写入尝试。纯上传或短连接可能始终由 Go 处理。安装失败时保留该方向的软件路径。接管后的错误不重发，遇到当前内核不支持的 KeyUpdate 将断开。
4. PaddingDirect 后转入直通的方向只统计原始流量，继续保留内层 TLS。HTTPS 大流量主要增长直通计数属于正常情况。可用独立的普通 TCP 长连接验证外层路径。恢复时选择「关闭外层加速」并新建连接。

计数位于 /var/run/mtk-vision-stats，由具备权限的核心在首次匹配连接时建立，按本次启动跨进程累加。仅统计填充结束后的数据，下载和上传分别显示 Go、kTLS、直通字节及内核接管失败次数。直通字节含内层 TLS 开销。关闭外层加速仍统计匹配的连接。缺测显示破折号。内核字节可能包含软件处理，需在板上对照全机 TLS 专用硬件完成量和错误计数，不能据此计算硬件命中率。

### 复现 Vision 模拟

在没有 MTK 私有接口的 Linux 主机运行，沿用上面的 CORE 设置。测试端、证书、REALITY 握手目标和策略文件均在本机临时环境内。

```sh
TEST="$TEST_DIR"/bench-vision-arm64.py
unshare -Ur python3 "$TEST" "$CORE" --round 1 --repeats 8 > vision-1.csv &&
unshare -Ur python3 "$TEST" "$CORE" --round 2 --repeats 8 > vision-2.csv
```

每轮 72 组，覆盖三档策略、三种外层、普通数据和内层 TLS 1.3、单连接与四连接、上传与下载。每条连接双向预热后逐块校验 SHA-256。第二轮反转测试顺序。CSV 为测量窗口增量，接管尝试一般发生在预热期，累计值另写到标准错误。脚本校验普通流量软件回退以及内层 TLS 直通，要求两轮退出码均为零。模拟吞吐不能换算为 BPI-R4 的实机速度。

## r25 · OpenClash 的 Mihomo Meta 核心

配套包 `mihomo-eip197` 适用于普通 filogic 的 BPI-R4 MT7990。源码固定为 MetaCubeX/mihomo v1.19.35，使用独立构建副本中的 MetaCubeX TLS v0.1.9 和 uTLS v1.9.0-alpha.1。Go 模块按上游 go.sum 验证。只在这两个副本中加入 Linux kTLS 接口，不改公共缓存，不改变上游的握手、证书校验或 REALITY 身份验证。

### 构建与启用

在已更新、安装 feeds 的完整源码根目录操作。先备份自己的配置。下例从仓库提供的 MT7990 配置构建。如果要同时编入 PassWall，可将第一行的基础配置替换为已经叠加 PassWall 片段的配置副本。

```sh
./scripts/kconfig.pl + defconfig/mt7988_mt7990.config defconfig/mt7988_mt7990-openclash.fragment > .config
make defconfig
make -j8
```

- 在 OpenClash 选择 Meta。常规核心为 `/etc/openclash/core/clash_meta`，小闪存模式可能迁移到 `/tmp/etc/openclash/core/clash_meta`。软件包安装到常规路径。保留旧配置升级、在线更新核心、切换 Smart 或 Oix 都可能替换加速版。请备份原核心并核对 `-v` 输出中的 v1.19.35-mtk1。
- 在 LuCI 的 MTK → EIP-197 → 应用加速 → OpenClash 选择「检查 Mihomo」。会同时检查已安装文件和运行中的核心，全都含策略与统计标记才允许启用。检查有 512 个进程、4 个不同文件、总计 192 MiB 和两秒的限制。标记只表明具备功能。
- 先确认驱动自检通过、硬件优先和相应接口就绪。Trojan 和 Vision 各自可选关闭、仅接收、接收和发送，默认都关闭。点击「应用 OpenClash」后新建连接。gRPC 复用现有 HTTP/2 连接时仍用旧策略。切回软件模式会暂停新接管，重新选择硬件优先后请再次应用。已保存的选择在硬件模式启动时恢复。关闭无需就绪的驱动或兼容核心。
- 不要关闭证书校验。使用 TCP 直连节点、TLS 1.3 AES-GCM，关闭代理链、附加加密、ECH 和特殊 TLS 包装。WebSocket 使用 HTTP/1.1，关闭 Early Data 和 HTTP Upgrade 伪装。gRPC 需要协商 h2。Vision 使用 VLESS TCP 和 xtls-rprx-vision，支持标准 TLS、uTLS 与 REALITY。

| 路径 | 接收 | 发送 |
| --- | --- | --- |
| Trojan TCP | 尝试内核接管 | 接收接管后尝试 |
| Trojan WS | 在 WebSocket 帧处理前尝试 | Go |
| Trojan gRPC | HTTP/2 协商后尝试，TCP 与 UDP 分池 | Go |
| Vision 外层 | PaddingEnd 后用 Go 继续接收至少 16 KiB，排空缓冲再尝试 | 接收接管成功且发送端填充结束后尝试 |
| Vision 直通 | 保留内层加密，仅计直通字节 | 同左 |

内核须支持本仓库 MTK 专用选项。安装前条件不足或安装失败时保留软件路径。发送失败不重放，接管后遇到当前内核无法处理的 KeyUpdate 会断开连接。纯上传或短连接可能一直使用 Go。

策略文件为 /var/run/mtk-mihomo-mode。计数文件 /var/run/mtk-mihomo-stats 按本次启动跨进程累计，使用独立于 sing-box 的 32 个小端 64 位计数器。需要具备创建和写入该文件权限的核心。TCP、WS、gRPC 和 Vision 分别记录 Go、内核、直通的收发字节及接管失败次数。关闭时仍统计匹配流量。直通计数含内层加密开销，WS 和 gRPC 含传输协议开销。不得把内核字节直接当作 EIP-197 硬件字节。实板验证需同时查看全机 TLS 硬件完成量、错误和回退增量。

### 两轮本机互通与吞吐测试

Linux 主机需要用户命名空间、qemu-aarch64-static、Python 3、OpenSSL、ARM64 加速版 Mihomo 与主机原生 sing-box 1.14.10 测试端。将 CORE 和 PEER 分别设为二者的路径。仅在没有 MTK 私有接口的模拟机使用下列命令。

```sh
TEST="$TEST_DIR"/bench-mihomo-arm64.py
unshare -Ur python3 "$TEST" "$CORE" "$PEER" --round 1 > mihomo-1.csv &&
unshare -Ur python3 "$TEST" "$CORE" "$PEER" --round 2 > mihomo-2.csv
```

每轮独立生成测试证书和本地节点，三种策略各启动一个新核心。第二轮反转策略、传输、内层和方向顺序，Trojan 额外使用 Chrome uTLS 指纹。每轮 108 组，每连接每方向预热后逐块校验 8 MiB 应用数据。单连接、四连接、上传、下载分别测量。窗口不含握手和预热。安装失败通常在预热阶段出现，预热计数输出到标准错误。CPU 秒只统计 Mihomo 对应的 QEMU 进程。测试要求内容校验、分路径计数、服务端处理和退出码均正常。
