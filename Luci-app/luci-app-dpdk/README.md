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
dpdk r9 使用逐批校验，需搭配 kmod-npu r22 和匹配的 v3 镜像分类扩展。
驱动在启动时连续测试两组不同的帧头，采样器在每次采样前再次自检。
每批回执核对序号、帧头校验值和分类计数。只有校验通过的批次才计入 NPU 帧数。
驱动过旧、探测失败或限流时由 CPU 处理。通信超时或回执异常会停用
镜像分类，直至重新加载固件并通过自检。普通转发保持原有路径。
独立升级插件和运行包不会修改 NPU 固件。
