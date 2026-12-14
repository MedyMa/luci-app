/* SPDX-License-Identifier: BSD-3-Clause OR GPL-2.0-only */
#ifndef R4_MIRROR_H
#define R4_MIRROR_H
#include <linux/types.h>
#include <linux/ioctl.h>

/* Fixed layout for 32/64-bit clients. Two VLAN tags fit in 22 bytes. */
#define R4_BATCH 128
struct r4_header {
	__u8 len;
	__u8 data[22];
	__u8 reserved;
};
struct r4_batch {
	__u32 count;
	__u8 ipv4, ipv6, arp, tagged;
	struct r4_header frame[R4_BATCH];
};
#define R4_CLASSIFY _IOWR('R', 0x71, struct r4_batch)
#endif
