// SPDX-License-Identifier: BSD-3-Clause
/* Advisory classifier. Neither its rules nor its answers enter the forwarding path. */
#include <arpa/inet.h>
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>
#include "flow.h"

static struct dpdk_flow_batch batch;
static struct flow_stats stats;
static struct {
    struct dpdk_tuple key;
    unsigned id;
} cache[512];
static int enabled, invalid;
static unsigned rule_count;
static unsigned pending[DPDK_FLOWS], copies[DPDK_FLOWS];
static uint64_t next_try;
/* A manually launched legacy monitor has no parent telemetry. */
static uint64_t cx0_until = UINT64_MAX;

static unsigned u16(const unsigned char *p)
{
    return (p[0] << 8) | p[1];
}

static uint64_t stamp(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return 0;
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

int cx0_allowed(void)
{
    uint64_t now = stamp();
    return now && now < cx0_until;
}

/* Reject fragments, unsupported extension chains, invalid lengths and
 * truncated headers. Ports must be from a complete transport header.
 */
static int parse(struct dpdk_tuple *t, const unsigned char *p, unsigned cap, unsigned wire)
{
    if (cap < 14 || cap > wire) return 0;
    unsigned type = u16(p + 12), off = 14, end;
    for (unsigned i = 0; i < 2 && (type == 0x8100 || type == 0x88a8); i++) {
        if (off + 4 > cap) return 0;
        type = u16(p + off + 2);
        off += 4;
    }
    if (type == 0x0800) {
        if (off + 20 > cap || p[off] >> 4 != 4 || (u16(p+off+6) & 0xbfff)) return 0;
        unsigned ihl = 4 * (p[off] & 15);
        end = off + u16(p + off + 2);
        if (ihl < 20 || end > wire) return 0;
        t->family = 4;
        t->proto = p[off+9];
        memcpy(t->src, p+off+12, 4);
        memcpy(t->dst, p+off+16, 4);
        off += ihl;
    } else if (type == 0x86dd) {
        if (off + 40 > cap || p[off] >> 4 != 6) return 0;
        end = off + 40 + u16(p+off+4);
        if (end > wire) return 0;
        t->family = 6;
        t->proto = p[off+6];
        memcpy(t->src, p+off+8, 16);
        memcpy(t->dst, p+off+24, 16);
        off += 40;
        for (unsigned i = 0; i < 4 && (t->proto == 0 || t->proto == 43 || t->proto == 60); i++) {
            if (off + 2 > cap) return 0;
            unsigned n = (p[off+1] + 1u) * 8;
            t->proto = p[off];
            off += n;
        }
    } else return 0;
    if (t->proto == IPPROTO_TCP) {
        if (off + 20 > cap) return 0;
        unsigned hdr = 4 * (p[off+12] >> 4);
        if (hdr < 20 || off + hdr > cap || off + hdr > end) return 0;
    } else if (t->proto == IPPROTO_UDP) {
        if (off + 8 > cap || off + 8 > end || u16(p+off+4) != end-off) return 0;
    } else return 0;
    memcpy(t->sport, p+off, 2);
    memcpy(t->dport, p+off+2, 2);
    return 1;
}

/* Independent CPU reference. Prefix comparison is bit-exact for /0 and
 * unaligned lengths. Rule IDs are one-based and ordered by file position. */
static unsigned reference(const struct dpdk_tuple *t)
{
    for (unsigned i = 0; i < rule_count; i++) {
        const struct dpdk_rule *r = &batch.rule[i];
        if (r->family != t->family || (r->proto && r->proto != t->proto) ||
            memcmp(t->dport, r->first, 2) < 0 || memcmp(t->dport, r->last, 2) > 0)
            continue;
        unsigned bytes = r->bits / 8, rem = r->bits % 8;
        if (memcmp(r->dst, t->dst, bytes)) continue;
        if (rem && ((r->dst[bytes] ^ t->dst[bytes]) & (255u << (8-rem)))) continue;
        return i+1;
    }
    return 0;
}

static int rules(FILE *f)
{
    unsigned n = 0;
    char line[160], ip[48], tail;
    while (fgets(line, sizeof(line), f)) {
        if (*line == '#') {
            int c;
            if (!strchr(line, '\n'))
                while ((c = fgetc(f)) != EOF && c != '\n') {}
            continue;
        }
        if (!strchr(line, '\n') && !feof(f)) return -1;
        if (*line == '\n' || !strcmp(line, "\r\n")) continue;
        unsigned bits, proto, first, last;
        if (n == DPDK_RULES ||
            sscanf(line,"%47[0-9a-fA-F:.]/%3u %3u %5u %5u %c",
                   ip,&bits,&proto,&first,&last,&tail) != 5 ||
            (proto && proto != 6 && proto != 17) || first > last || last > 65535)
            return -1;
        struct dpdk_rule *r = &batch.rule[n++];
        int v6 = strchr(ip, ':') != NULL;
        if (bits > (v6 ? 128u : 32u) || inet_pton(v6 ? AF_INET6 : AF_INET, ip, r->dst) != 1)
            return -1;
        r->family = v6 ? 6 : 4;
        r->proto = proto;
        r->bits = bits;
        r->first[0] = first >> 8;
        r->first[1] = first;
        r->last[0] = last >> 8;
        r->last[1] = last;
    }
    return ferror(f) ? -1 : (int)n;
}

void flow_init(void)
{
    /* The managed sampler inherits an absolute CLOCK_MONOTONIC deadline.
     * Check again after EAL setup and before every mailbox submission. */
    const char *limit = getenv("MTK_CX0_UNTIL_NS");
    if (limit) {
        char *end;
        errno = 0;
        unsigned long long n = strtoull(limit, &end, 10);
        uint64_t now = stamp();
        cx0_until = !errno && *limit >= '0' && *limit <= '9' && !*end &&
                    now && n > now && n - now <= 5000000000ULL ? n : 0;
    }
    FILE *f = fopen("/etc/dpdk-flow.rules", "r");
    if (!f) { invalid = 1; return; }
    int n = rules(f);
    fclose(f);
    invalid = n < 0;
    enabled = n > 0;
    rule_count = enabled ? (unsigned)n : 0;
}

void flow_flush(int *fd)
{
    unsigned n = batch.count, ids = 0;
    if (!n) return;
    /* Time the CPU reference only when we can submit a matching batch. */
    uint64_t start = *fd >= 0 && next_try != UINT64_MAX ? stamp() : 0;
    int attempt = start && !stats.mismatch && start >= next_try && start < cx0_until;
    for (unsigned i = 0; i < n; i++)
        ids |= reference(&batch.tuple[i]) << (4*i);
    uint64_t submit = attempt ? stamp() : 0;
    if (submit >= start && submit && submit < cx0_until) {
        uint64_t host = submit - start;
        start = submit;
        int rc = ioctl(*fd, DPDK_FLOW_CLASSIFY, &batch);
        int error = errno;
        uint64_t elapsed = stamp() - start;
        next_try = start + 4000000;
        if (!rc && batch.count == n && batch.result == ids) {
            stats.host_ns += host;
            stats.roundtrip_ns += elapsed;
            stats.verified += n;
            stats.batches++;
            ids = batch.result;
        } else if (rc && error == EAGAIN) {
            stats.throttle += n;
        } else if (rc && error == ENOTTY) {
            next_try = UINT64_MAX; /* v4 still supports L2 */
        } else {
            stats.mismatch++;
            close(*fd);
            *fd = -1;
        }
    } else if (*fd >= 0 && next_try != UINT64_MAX) stats.throttle += n;
    for (unsigned i = 0; i < n; i++) {
        unsigned id = (ids >> (4*i)) & 15;
        unsigned slot = pending[i];
        cache[slot].key = batch.tuple[i];
        cache[slot].id = id;
        if (id) stats.matched[id-1] += copies[i];
    }
    batch.count = 0;
}

void flow_packet(int *fd, const unsigned char *p, unsigned cap, unsigned wire)
{
    struct dpdk_tuple key = {0};
    if (!enabled || !parse(&key, p, cap, wire)) return;
    const unsigned char *bytes = (const unsigned char *)&key;
    unsigned hash = 2166136261u;
    for (unsigned i = 0; i < sizeof(key); i++) hash = (hash ^ bytes[i]) * 16777619u;
    unsigned slot = hash % 512;
    stats.packets++;
    if (!memcmp(&cache[slot].key, &key, sizeof(key))) {
        stats.hits++;
        if (cache[slot].id) stats.matched[cache[slot].id-1]++;
        return;
    }
    /* Coalesce a burst before the first reply populates the local cache.
     * Only unique tuples consume a mailbox slot. Charge every frame once. */
    for (unsigned i = 0; i < batch.count; i++) {
        if (pending[i] == slot && !memcmp(&batch.tuple[i], &key, sizeof(key))) {
            copies[i]++;
            stats.hits++;
            return;
        }
    }
    copies[batch.count] = 1;
    pending[batch.count] = slot;
    batch.tuple[batch.count++] = key;
    if (batch.count == DPDK_FLOWS) flow_flush(fd);
}

void flow_report(void)
{
    printf("\"flow\":{\"enabled\":%s,\"invalid\":%s,\"packets\":%u,\"hits\":%u,"
           "\"verified\":%u,\"errors\":%u,\"throttled\":%u,\"batches\":%u,"
           "\"cpu_ns\":%llu,\"ioctl_ns\":%llu,\"matches\":[",
           enabled ? "true" : "false", invalid ? "true" : "false", stats.packets,
           stats.hits, stats.verified, stats.mismatch, stats.throttle, stats.batches,
           stats.host_ns, stats.roundtrip_ns);
    for (unsigned i = 0; i < DPDK_RULES; i++) printf("%s%u",i?",":"",stats.matched[i]);
    /* Pass this exact rule snapshot to the PPE reducer. The parent
     * removes it before publishing the monitor JSON. */
    printf("],\"rule_bank\":\"");
    const unsigned char *bank = (const unsigned char *)batch.rule;
    for (unsigned i = 0; i < rule_count * sizeof(batch.rule[0]); i++)
        printf("%02x", bank[i]);
    printf("\"},");
}
