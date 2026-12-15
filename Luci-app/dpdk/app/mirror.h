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

/* v5: fixed-size, network-order tuples. IPv4 uses the first four bytes.
 * One result nibble per tuple: zero for no match, 1..8 for the first rule.
 * No application payload, variable offsets or firmware pointers cross ABI.
 */
#define DPDK_FLOWS 8
#define DPDK_RULES 8
struct dpdk_tuple {
	__u8 family, proto, sport[2], dport[2], src[16], dst[16], pad[2];
};
struct dpdk_rule {
	__u8 family, bits, proto, pad, first[2], last[2], dst[16];
};
struct dpdk_flow_batch {
	__u32 count, result;
	struct dpdk_rule rule[DPDK_RULES];
	struct dpdk_tuple tuple[DPDK_FLOWS];
};
#define DPDK_FLOW_CLASSIFY _IOWR('R', 0x73, struct dpdk_flow_batch)
#endif
