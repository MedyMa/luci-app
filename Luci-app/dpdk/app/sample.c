// SPDX-License-Identifier: BSD-3-Clause
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <poll.h>
#include <stdlib.h>
#include <sys/file.h>
#include <time.h>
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

#ifdef MTK_AF_PACKET_RX_FD
int mtk_af_packet_rx_info(uint16_t port_id, uint64_t *packets);
#endif

struct counters {
    unsigned ipv4, ipv6, arp, tagged, tops, cpu;
    unsigned busy, deferred;
    const char *reason;
    uint64_t next_l2;
};

static void classify_cpu(const unsigned char *p, unsigned len, struct counters *s)
{
    if (len < 14) return;
    unsigned at = 12, type = (p[at] << 8) | p[at+1];
    s->tagged += type == 0x8100 || type == 0x88a8;
    while ((type == 0x8100 || type == 0x88a8) && at + 6 <= len) {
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
static int open_classifier(struct counters *s, volatile sig_atomic_t *quit)
{
    s->reason = "unavailable";
    int fd = open("/proc/npu/mirror", O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return -1;
    for (unsigned pass = 0; pass < 2; pass++) {
        struct dpdk_batch probe = { .count = 8 };
        for (unsigned i = 0; i < probe.count; i++) {
            probe.frame[i].len = 14;
            probe.frame[i].data[12] = pass ? 0x86 : 0x08;
            probe.frame[i].data[13] = pass ? 0xdd : 0x00;
        }
        /* A competing monitor can hold the shared mailbox at startup.
         * Only retry an unaccepted probe, never a traffic batch or a
         * failed verification. Recheck the original deadline on retry. */
        for (unsigned attempt = 0; ; attempt++) {
            if (*quit || !cx0_allowed()) {
                s->reason = "expired";
                goto fail;
            }
            int rc = ioctl(fd, DPDK_CLASSIFY_VERIFIED, &probe);
            if (!rc) break;
            if (rc < 0 && errno == EAGAIN) {
                if (!attempt) {
                    usleep(5000);
                    continue;
                }
                s->reason = "probe_busy";
            } else {
                s->reason = "probe_failed";
            }
            goto fail;
        }
        if (probe.count != 8 ||
            probe.ipv4 != (pass ? 0 : 8) || probe.ipv6 != (pass ? 8 : 0) ||
            probe.arp || probe.tagged) {
            s->reason = "probe_failed";
            goto fail;
        }
        /* Keep probes and the first real batch outside the 4 ms limit. */
        usleep(5000);
    }
    s->reason = NULL;
    return fd;
fail:
    close(fd);
    return -1;
}

/* A monitor worker owns exactly one sample. The open descriptor moves
 * into monitor() after EAL startup. Startup errors exit the worker. */
static int prepared_fd = -1;
static const char *prepared_reason = "load_gate";

void monitor_prepare(volatile sig_atomic_t *quit)
{
    struct counters probe = { .reason = "load_gate" };
    flow_init();
    if (!*quit && cx0_allowed()) {
        /* The managed worker already owns this per-PID temporary path.
         * Signal probe activity without publishing an empty sample. A
         * terminated child releases the lock even before parent cleanup. */
        int phase = -1;
        const char *marker = getenv("MTK_CX0_PROBE_FILE");
        char tmp[96];
        snprintf(tmp, sizeof(tmp), "/var/run/dpdk-sample.json.%ld", (long)getppid());
        if (marker && !strcmp(marker, tmp)) {
            phase = open(tmp, O_CREAT | O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
            if (phase >= 0 && flock(phase, LOCK_EX | LOCK_NB)) {
                close(phase);
                phase = -1;
            }
        }
        prepared_fd = open_classifier(&probe, quit);
        if (phase >= 0) close(phase);
    }
    prepared_reason = probe.reason;
}

/* A failed or throttled batch is counted locally exactly once. */
static void classify(int *fd, struct dpdk_batch *b, struct counters *s)
{
    unsigned n = b->count;
    if (!n) return;
    struct counters expected = {0};
    for (unsigned i = 0; i < n; i++)
        classify_cpu(b->frame[i].data, b->frame[i].len, &expected);
    if (*fd >= 0 && !cx0_allowed()) {
        s->reason = "expired";
        close(*fd);
        *fd = -1;
    }
    /* The driver copies a full batch before checking its shared 4 ms
     * mailbox limit. Avoid known-busy calls without stalling RX. */
    uint64_t now = rte_get_timer_cycles();
    if (*fd >= 0 && now >= s->next_l2) {
        int rc = ioctl(*fd, DPDK_CLASSIFY_VERIFIED, b);
        if (!rc && b->count == n &&
            b->ipv4 == expected.ipv4 && b->ipv6 == expected.ipv6 &&
            b->arp == expected.arp && b->tagged == expected.tagged) {
            s->ipv4 += b->ipv4;
            s->ipv6 += b->ipv6;
            s->arp += b->arp;
            s->tagged += b->tagged;
            s->tops += n;
            s->next_l2 = now + rte_get_timer_hz() / 250;
            b->count = 0;
            return;
        }
        if (rc < 0 && errno == EAGAIN) {
            /* A competing lock can clear immediately. Only a successful
             * submission establishes a known four-millisecond interval. */
            s->busy += n;
        } else {
            s->reason = "batch_failed";
            close(*fd);
            *fd = -1;
        }
    } else if (*fd >= 0) {
        s->deferred += n;
    }
    s->ipv4 += expected.ipv4;
    s->ipv6 += expected.ipv6;
    s->arp += expected.arp;
    s->tagged += expected.tagged;
    s->cpu += n;
    b->count = 0;
}

/* Wait on the very socket that owns the mmap ring. A packet arriving
 * between the empty burst and ppoll also makes the socket readable. */
static void wait_rx(struct pollfd *rx, unsigned idle)
{
    if (rx->fd >= 0) {
        struct timespec timeout = { .tv_nsec = 100000L << (idle / 8) };
        int rc = ppoll(rx, 1, &timeout, NULL);
        if (!rc || (rc < 0 && errno == EINTR)) return;
        if (rc > 0 && !(rx->revents & (POLLERR | POLLHUP | POLLNVAL))) return;
        /* Recheck the ring now, then keep the original short wait. */
        rx->fd = -1;
        return;
    }
    usleep(100);
}

int monitor(const char *iface, unsigned index, uint16_t port, volatile sig_atomic_t *quit)
{
    struct rte_mbuf *pkts[32];
    struct dpdk_batch batch = {0};
    struct counters s = { .reason = prepared_reason };
    unsigned count = 0, idle = 0;
    unsigned long long bytes = 0;
    struct pollfd rx = { .fd = -1, .events = POLLIN };
#ifdef MTK_AF_PACKET_RX_FD
    rx.fd = mtk_af_packet_rx_info(port, NULL);
#endif
    int fd = prepared_fd;
    prepared_fd = -1;
    if (fd >= 0 && !cx0_allowed()) {
        close(fd);
        fd = -1;
        s.reason = "expired";
    }
    int verified = fd >= 0;
    uint64_t start = rte_get_timer_cycles(), hz = rte_get_timer_hz();
    while (!*quit && count < 65536 && rte_get_timer_cycles() - start < 2*hz) {
        uint16_t n = rte_eth_rx_burst(port, 0, pkts, RTE_MIN(65536u-count, 32u));
        if (!n) {
            /* Only the empty-queue timeout grows. Packet arrival wakes us. */
            if (idle < 24) idle++;
            wait_rx(&rx, idle);
            continue;
        }
        idle = 0;
        for (unsigned i = 0; i < n; i++) {
            unsigned len = rte_pktmbuf_pkt_len(pkts[i]);
            unsigned char scratch[160];
            unsigned cap = RTE_MIN((unsigned)sizeof(scratch), len);
            const unsigned char *src = rte_pktmbuf_read(pkts[i], 0, cap, scratch);
            if (!src) {
                /* Do not publish an unreadable frame as unclassified traffic. */
                for (; i < n; i++) rte_pktmbuf_free(pkts[i]);
                if (fd >= 0) close(fd);
                return 1;
            }
            unsigned l2 = RTE_MIN((unsigned)sizeof(batch.frame[0].data), cap);
            flow_packet(&fd, src, cap, len);
            if (fd < 0) {
                /* A flow fault can close the fd with a partial L2 batch
                 * pending. It is accounted separately at the final flush. */
                classify_cpu(src, l2, &s);
                s.cpu++;
            } else {
                struct dpdk_header *h = &batch.frame[batch.count++];
                h->len = l2;
                if (l2) memcpy(h->data, src, l2);
                if (l2 < sizeof(h->data)) memset(h->data + l2, 0, sizeof(h->data) - l2);
                if (batch.count == DPDK_BATCH) classify(&fd, &batch, &s);
            }
            rte_pktmbuf_free(pkts[i]);
            bytes += len;
            count++;
        }
    }
    /* Seal duration and socket drops at the end of RX, before any final
     * CX0 round trip or the delay between L2 and tuple submissions. */
    uint64_t elapsed = rte_get_timer_cycles() - start;
    struct rte_eth_stats quality = {0};
    int measured = !*quit && !rte_eth_stats_get(port, &quality);
#ifdef MTK_AF_PACKET_RX_FD
    uint64_t socket_packets = 0;
    int have_packets = measured && mtk_af_packet_rx_info(port, &socket_packets) >= 0;
    if (have_packets && socket_packets < count + quality.imissed) measured = 0;
#endif
    if (!*quit) {
        classify(&fd, &batch, &s);
        if (fd >= 0 && count) usleep(4500);
        flow_flush(&fd);
    }
    const char *classifier = !verified ? "cpu" : fd < 0 ? "fallback" :
                             s.tops ? "active" : "ready";
    if (fd >= 0) close(fd);
    if (*quit || if_nametoindex(iface) != index) return 1;
    /* A starved or inconsistent queue cannot establish an idle sample. */
    if (!measured || quality.rx_nombuf || quality.ipackets != count ||
        s.cpu + s.tops != count || s.busy + s.deferred > s.cpu ||
        quality.ibytes != bytes || quality.ierrors > count ||
        (!count && quality.imissed))
        return 1;
    printf("{\"classifier\":\"%s\",", classifier);
    printf("\"cpu_frames\":%u,\"rx_wait\":\"%s\",", s.cpu, rx.fd >= 0 ? "socket" : "timer");
#ifdef MTK_AF_PACKET_RX_FD
    if (have_packets) printf("\"socket_packets\":%llu,", (unsigned long long)socket_packets);
#endif
    if (s.reason || (verified && fd < 0))
        printf("\"classifier_reason\":\"%s\",", s.reason ? s.reason : "flow_failed");
    printf("\"l2_busy_frames\":%u,\"l2_deferred_frames\":%u,", s.busy, s.deferred);
    flow_report();
    printf("\"socket_drops\":%llu,\"truncated\":%llu,",
               (unsigned long long)quality.imissed, (unsigned long long)quality.ierrors);
    printf("\"duration_ms\":%llu,\"limited\":%s,\"frames\":%u,\"bytes\":%llu,\"ipv4\":%u,"
           "\"ipv6\":%u,\"arp\":%u,\"tagged\":%u,\"npu_frames\":%u}\n",
           (unsigned long long)((elapsed * 1000 + hz - 1) / hz),
           count == 65536 ? "true" : "false", count, bytes, s.ipv4, s.ipv6, s.arp, s.tagged, s.tops);
    return 0;
}
