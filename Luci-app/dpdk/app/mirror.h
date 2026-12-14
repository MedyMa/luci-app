/* SPDX-License-Identifier: BSD-3-Clause OR GPL-2.0-only */
#ifndef DPDK_MIRROR_H
#define DPDK_MIRROR_H
#include <linux/types.h>
#include <linux/ioctl.h>

/* Fixed layout for 32/64-bit clients. Two VLAN tags fit in 22 bytes. */
#define DPDK_BATCH 128
struct dpdk_header {
	__u8 len;
	__u8 data[22];
	__u8 reserved;
};
struct dpdk_batch {
	__u32 count;
	__u8 ipv4, ipv6, arp, tagged;
	struct dpdk_header frame[DPDK_BATCH];
};
#define DPDK_CLASSIFY _IOWR('R', 0x71, struct dpdk_batch)
/* Same layout, require an acknowledgement bound to this batch. */
#define DPDK_CLASSIFY_VERIFIED _IOWR('R', 0x72, struct dpdk_batch)
#endif
