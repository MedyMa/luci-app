/* SPDX-License-Identifier: BSD-3-Clause OR GPL-2.0-only */
#ifndef MTK_DMA_H
#define MTK_DMA_H
#include <linux/types.h>
#define Z_NAME "mt7988-dma-v1"
#define Z_MAGIC 0x34444d01U
#define Z_BYTES 0x200000U
#define Z_RX 128U
#define Z_TX 256U
#define Z_BUFS 512U
#define Z_ROOM 2048U
#define Z_LEN 1536U
#define Z_START 1
#define Z_SYNC 2
#define Z_STOP 3
#define Z_OWN (1u<<31)
#define Z_LAST (1u<<30)
struct zd { __u32 addr, next, ctl, dst, meta, w6, w7, w8; };
struct zmem {
    __u32 magic, base, online, offset;
    __u32 rx_cpu, tx_cpu, release, done;
    __u8 mac[2][6];
    struct zd rx[Z_RX] __attribute__((aligned(64)));
    struct zd tx[Z_TX];
    __u8 buf[Z_BUFS][Z_ROOM] __attribute__((aligned(64)));
};
#define Z_TX_BUS(base,i) ((__u32)((base)+__builtin_offsetof(struct zmem,tx)+(i)*sizeof(struct zd)))
#define Z_BUF_BUS(base,i) ((__u32)((base)+__builtin_offsetof(struct zmem,buf)+(i)*Z_ROOM))
static inline int z_valid_tx(__u32 base, __u32 bus)
{
    return bus >= Z_TX_BUS(base,0) && bus < Z_TX_BUS(base,Z_TX) &&
        !((bus-Z_TX_BUS(base,0)) % sizeof(struct zd));
}
#endif
