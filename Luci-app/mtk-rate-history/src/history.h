// SPDX-License-Identifier: GPL-2.0-only
#ifndef MTK_HISTORY_ABI_H
#define MTK_HISTORY_ABI_H
#include <net/if.h>
#include <stdint.h>
#include <stddef.h>
#ifndef HISTORY_PATH
#define HISTORY_PATH "/var/run/mtk-rate-history.v1"
#endif
#ifndef EIP
#define EIP "/sys/module/crypto_eip_inline"
#endif
#define LAB "/var/run/netns/dpdklab"
#define MAX_PORTS 64
#define NET_COUNT 62
#define AES_COUNT 22
#define MAX_ROWS (MAX_PORTS+1)

struct sample { uint64_t ms, first, second; };
struct key { char name[IFNAMSIZ]; uint64_t id, ns; };
struct reading { struct key key; struct sample data; };
struct slot { struct key key; uint32_t next, count; };
_Static_assert(sizeof(struct slot)==40 && sizeof(struct sample)==24 &&
               __BYTE_ORDER__==__ORDER_LITTLE_ENDIAN__, "history ABI");
static struct slot slots[MAX_ROWS]; /* Index 0 reserved for AES. */
static const size_t base = sizeof(slots);
static const size_t size = sizeof(slots) + sizeof(struct sample)*(AES_COUNT+NET_COUNT*MAX_PORTS);
#endif
