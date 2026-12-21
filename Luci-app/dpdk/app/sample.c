// SPDX-License-Identifier: BSD-3-Clause
#include <signal.h>
#include <sys/ioctl.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <net/if.h>
#include <rte_ethdev.h>
#include <rte_cycles.h>
#include "mirror.h"
#include "flow.h"
#include "lab.h"

struct counters {
    unsigned ipv4, ipv6, arp, tagged, tops;
};

static void classify_cpu(const struct dpdk_header *h, struct counters *s)
{
    const unsigned char *p = h->data;
    if (h->len < 14) return;
    unsigned at = 12, type = (p[at] << 8) | p[at+1];
    s->tagged += type == 0x8100 || type == 0x88a8;
    while ((type == 0x8100 || type == 0x88a8) && at + 6 <= h->len) {
        at += 4;
        type = (p[at] << 8) | p[at+1];
    }
    s->ipv4 += type == 0x0800;
    s->ipv6 += type == 0x86dd;
    s->arp += type == 0x0806;
}

/* Require per-batch SRAM verification. An older driver rejects this
 * ioctl, so use CPU classification for the entire sample in that case.
 * Neither of the two known-answer probes contributes to traffic counters.
 */
static int open_classifier(void)
{
    int fd = open("/proc/npu/mirror", O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return -1;
    for (unsigned pass = 0; pass < 2; pass++) {
        struct dpdk_batch probe = { .count = 8 };
        for (unsigned i = 0; i < probe.count; i++) {
            probe.frame[i].len = 14;
            probe.frame[i].data[12] = pass ? 0x86 : 0x08;
            probe.frame[i].data[13] = pass ? 0xdd : 0x00;
        }
        if (!cx0_allowed() || ioctl(fd, DPDK_CLASSIFY_VERIFIED, &probe) || probe.count != 8 ||
            probe.ipv4 != (pass ? 0 : 8) || probe.ipv6 != (pass ? 8 : 0) ||
            probe.arp || probe.tagged) {
            close(fd);
            return -1;
        }
        /* Keep probes and the first real batch outside the 4 ms limit. */
        usleep(5000);
    }
    return fd;
}

/* A failed or throttled batch is counted locally exactly once. */
static void classify(int *fd, struct dpdk_batch *b, struct counters *s)
{
    unsigned n = b->count;
    if (!n) return;
    struct counters expected = {0};
    for (unsigned i = 0; i < n; i++) classify_cpu(&b->frame[i], &expected);
    if (*fd >= 0 && !cx0_allowed()) {
        close(*fd);
        *fd = -1;
    }
    if (*fd >= 0) {
        int rc = ioctl(*fd, DPDK_CLASSIFY_VERIFIED, b);
        if (!rc && b->count == n &&
            b->ipv4 == expected.ipv4 && b->ipv6 == expected.ipv6 &&
            b->arp == expected.arp && b->tagged == expected.tagged) {
            s->ipv4 += b->ipv4;
            s->ipv6 += b->ipv6;
            s->arp += b->arp;
            s->tagged += b->tagged;
            s->tops += n;
            b->count = 0;
            return;
        }
        if (!rc || errno != EAGAIN) {
            close(*fd);
            *fd = -1;
        }
    }
    s->ipv4 += expected.ipv4;
    s->ipv6 += expected.ipv6;
    s->arp += expected.arp;
    s->tagged += expected.tagged;
    b->count = 0;
}

int monitor(const char *iface, unsigned index, uint16_t port, volatile sig_atomic_t *quit)
{
    struct rte_mbuf *pkts[32];
    struct dpdk_batch batch = {0};
    struct counters s = {0};
    unsigned count = 0;
    unsigned long long bytes = 0;
    flow_init();
    int fd = cx0_allowed() ? open_classifier() : -1;
    int verified = fd >= 0;
    uint64_t start = rte_get_timer_cycles(), hz = rte_get_timer_hz();
    while (!*quit && count < 65536 && rte_get_timer_cycles() - start < 2*hz) {
        uint16_t n = rte_eth_rx_burst(port, 0, pkts, RTE_MIN(65536u-count, 32u));
        for (unsigned i = 0; i < n; i++) {
            unsigned len = rte_pktmbuf_pkt_len(pkts[i]);
            struct dpdk_header h = {0};
            unsigned char scratch[160];
            unsigned cap = RTE_MIN((unsigned)sizeof(scratch), len);
            const unsigned char *src = rte_pktmbuf_read(pkts[i], 0, cap, scratch);
            if (src) {
                h.len = RTE_MIN((unsigned)sizeof(h.data), cap);
                memcpy(h.data, src, h.len);
                flow_packet(&fd, src, cap, len);
            }
            rte_pktmbuf_free(pkts[i]);
            bytes += len;
            count++;
            batch.frame[batch.count++] = h;
            if (batch.count == DPDK_BATCH) classify(&fd, &batch, &s);
        }
        if (!n) usleep(100);
    }
    if (!*quit) {
        classify(&fd, &batch, &s);
        if (fd >= 0 && count) usleep(4500);
        flow_flush(&fd);
    }
    const char *classifier = !verified ? "cpu" : fd < 0 ? "fallback" :
                             s.tops ? "active" : "ready";
    if (fd >= 0) close(fd);
    if (*quit || if_nametoindex(iface) != index) return 1;
    struct rte_eth_stats quality = {0};
    int measured = !rte_eth_stats_get(port, &quality);
    /* A starved or inconsistent queue cannot establish an idle sample. */
    if (!measured || quality.rx_nombuf || quality.ipackets != count ||
        quality.ibytes != bytes || quality.ierrors > count ||
        (!count && quality.imissed))
        return 1;
    printf("{\"classifier\":\"%s\",", classifier);
    flow_report();
    printf("\"socket_drops\":%llu,\"truncated\":%llu,",
               (unsigned long long)quality.imissed, (unsigned long long)quality.ierrors);
    printf("\"duration_ms\":%llu,\"limited\":%s,\"frames\":%u,\"bytes\":%llu,\"ipv4\":%u,"
           "\"ipv6\":%u,\"arp\":%u,\"tagged\":%u,\"npu_frames\":%u}\n",
           (unsigned long long)((rte_get_timer_cycles()-start)*1000/hz),
           count == 65536 ? "true" : "false", count, bytes, s.ipv4, s.ipv6, s.arp, s.tagged, s.tops);
    return 0;
}
