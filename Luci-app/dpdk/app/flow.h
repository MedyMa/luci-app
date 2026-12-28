/* SPDX-License-Identifier: BSD-3-Clause */
#ifndef DPDK_FLOW_H
#define DPDK_FLOW_H
#include "mirror.h"

struct flow_stats {
    unsigned packets, hits, verified, mismatch, batches, throttle, matched[DPDK_RULES];
    unsigned long long host_ns, roundtrip_ns;
};

/* The monitor lives for one sample. No cache entry survives a rule reload. */
void flow_init(void);
int cx0_allowed(void);
void flow_packet(int *fd, const unsigned char *p, unsigned captured, unsigned wire);
void flow_flush(int *fd);
void flow_report(void);
#endif
