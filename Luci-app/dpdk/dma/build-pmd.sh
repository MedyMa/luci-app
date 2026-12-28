#!/bin/bash
# Run from an empty output directory with the matching OpenWrt SDK in PATH.
set -euo pipefail
dir=$(dirname "$(realpath "$0")")
archive=$(realpath "${1:?Supply dpdk-24.11.8.tar.xz}")
expected=$(sed -n 's/^PKG_HASH:=//p' "$dir/../Makefile")
[[ $(sha256sum "$archive" | cut -d' ' -f1) == "$expected" ]]
mkdir src
tar -xf "$archive" --strip-components=1 -C src
mkdir src/app/exclusive
cp "$dir"/{main.c,pmd.c,zc.c,zc.h,zc_api.h,meson.build} src/app/exclusive/
sed -i "/^apps = \[/a\        'exclusive'," src/app/meson.build
meson setup --cross-file "$dir/arm64.ini" -Denable_libs=ethdev \
    -Denable_drivers=bus/vdev,mempool/ring -Denable_apps=exclusive \
    -Dtests=false -Dmax_numa_nodes=1 -Dmax_lcores=8 -Ddefault_library=static \
    -Dexamples='' -Dc_args=-D_GNU_SOURCE build src
ninja -j"${JOBS:-2}" -C build app/dpdk-exclusive
