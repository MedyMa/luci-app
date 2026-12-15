#!/bin/bash
# K must be a disposable, prepared MTK kernel tree. No installation or flashing.
set -euo pipefail
dir=$(dirname "$(realpath "$0")")
export K=$(realpath "${K:?prepared kernel tree}")
export SDK=$(realpath "${SDK:?OpenWrt SDK}")
export PMD=$(realpath "${PMD:?dpdk-exclusive binary}")
v=${1:?24 or 25}
case $v in 24) series=6.6;; 25) series=6.12;; *) exit 2;; esac
export ARCH=arm64 CROSS_COMPILE=aarch64-openwrt-linux-musl-
test -x "$PMD" && test -x "$SDK/staging_dir/host/bin/mkimage" || exit 1
if [[ ${2:-} != --pack ]]; then
    (
        cd "$K"
        [[ $(make -s kernelversion) == "$series".* ]]
        patch --dry-run --batch --forward -p1 --fuzz=0 < "$dir/ethernet-$v.patch"
        patch --batch --forward -p1 --fuzz=0 < "$dir/ethernet-$v.patch"
        cp "$dir"/{mtk_zc.inc,zc.h} drivers/net/ethernet/mediatek/
        dt=arch/arm64/boot/dts/mediatek/dpdk-dma.dts
        cp "$dir/dpdk-dma.dts" "$dt"
        if [[ $v == 24 ]]; then sed -i '1i#define LINUX_66' "$dt"; fi
        cp "$dir/config-$v" .config
        sh "$dir/configure"
        make -j"${JOBS:-2}" Image mediatek/dpdk-dma.dtb
    )
fi
grep -qx 'CONFIG_MTK_DPDK_DMA=y' "$K/.config"
cp "$K/arch/arm64/boot/Image" .
cp "$K/arch/arm64/boot/dts/mediatek/dpdk-dma.dtb" lab.dtb
cp "$dir/fit.its" .
bash "$dir/ram"
PATH="$K/scripts/dtc:$PATH" "$SDK/staging_dir/host/bin/mkimage" -f fit.its dpdk-dma.itb
