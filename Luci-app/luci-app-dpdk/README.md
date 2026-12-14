# DPDK

LuCI 菜单位于 MTK → DPDK。普通模式保留内核和 NPU HNAT 转发。
旁路模式仅观察所选接口可见的流量，硬件转发的报文可能不可见。
五核平均负载达到 95% 或单轮达到 65,536 帧时，采样间隔从 1 秒
延长至 3 秒。每轮最多 2 秒。镜像分类帧数与 TOPS 隧道回送分别统计。

## 单独构建

在带有 Python 3、ip-full 和 LuCI 软件源的 MediaTek ARM64 SDK 中，
将本仓库的 Luci-app/dpdk 和 Luci-app/luci-app-dpdk 两个目录
复制到 package/local/。在 SDK 根目录执行以下命令。

```sh
make defconfig
make package/local/dpdk/compile V=s
make package/local/luci-app-dpdk/compile V=s
```

使用 24.10 SDK 生成 IPK，使用 25.12 SDK 生成 APK。两者均可在
bin/ 下查找。安装时需要匹配目标架构、发行版和签名。若使用本项目的
完整源码树，两包已放在 package/mtk/applications/，直接使用该路径构建，
无需再复制。独立网口需要另行编译匹配内核的 dpdk-uio。
普通与旁路模式无需 UIO 或 kmod-npu-dpdk。

当前原厂 TOPS 镜像没有镜像分类协议，镜像帧头由 CPU 分类。
dpdk r9 使用逐批校验，需搭配 kmod-npu r22 和匹配的 v3 镜像分类扩展，或 r23 和匹配的 v4 扩展。
v4 将每批校验和分类的 CCOUNT 周期随回执返回。/proc/npu/mirror-load
提供最近约 6 秒内的周期数、分类耗时、窗口长度、时钟频率和 Core0 分类占用。
为避免重复计算，Core0 取原厂忙时与实测分类占用的较大值。两者部分重叠或
统计窗口不一致时，五核平均使用率为估计值，无法精确分离原厂中断耗时。
低于 0.01% 的非零值显示为 <0.01%，95% 降频按未格式化的五核平均值判断。
驱动在启动时连续测试两组不同的帧头，采样器在每次采样前再次自检。
每批回执核对序号、帧头校验值和分类计数。只有校验通过的批次才计入 NPU 帧数。
驱动过旧、探测失败或限流时由 CPU 处理。通信超时或回执异常会停用
镜像分类，直至重新加载固件并通过自检。普通转发保持原有路径。
独立升级插件和运行包不会修改 NPU 固件。
