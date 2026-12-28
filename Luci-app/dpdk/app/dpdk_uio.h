/* SPDX-License-Identifier: BSD-3-Clause OR GPL-2.0-only */
#ifndef DPDK_UIO_H
#define DPDK_UIO_H
#include <linux/types.h>
#define DPDK_UIO_MAGIC 0x52345502U
#define SLOTS 128U
#define FRAME 1522U
struct dpdk_slot {
    __u16 len;
    __u8 data[FRAME];
};
struct dpdk_queue {
    __u32 head __attribute__((aligned(64)));
    __u32 tail __attribute__((aligned(64)));
    struct dpdk_slot slot[SLOTS];
};
struct dpdk_map {
    __u32 magic, port, online, drops;
    __u8 mac[6];
    struct dpdk_queue rx, tx;
};
#endif
