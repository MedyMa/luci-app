// SPDX-License-Identifier: Apache-2.0
// A single-threaded, read-only observer. Only validated names and endpoint
// hints cross the snapshot boundary. Split TLS bytes stay in RAM for 2 s.
#include "dns.h"
#include "packets.h"
#include <stdlib.h>

struct tuple {
    byte src[16], dst[16];
    uint16_t family, sp, dp, id;
};

struct record {
    struct record *next, *older, *newer;
    struct tuple key;
    double until;
    uint32_t seq, slot;
    size_t len;
    byte data[];
};

struct table {
    struct record **buckets, *first, *last;
    unsigned mask;
    unsigned count;
};

// Bound bucket storage in proportion to each independent row limit.
#define TABLE(name, slots) static struct record *name##_slots[slots]; \
    static struct table name = { .buckets = name##_slots, .mask = (slots) - 1 }
TABLE(pending, 1024);
TABLE(names, 4096);
TABLE(partial, 128);

// DNS permits several aliases per pair. TCP stores one host per tuple.
static uint32_t bucket(const struct tuple *key, const char *host)
{
    uint32_t h = hash_bytes(2166136261u, key, sizeof(*key));
    if (host) h = hash_bytes(h, host, strlen(host));
    return h;
}

static struct record *find_record(struct table *t, unsigned slot,
                                  const struct tuple *key, const char *host)
{
    for (struct record *r = t->buckets[slot]; r; r = r->next)
        if (!memcmp(&r->key, key, sizeof(*key)) && (!host || !strcmp((char *)r->data, host)))
            return r;
    return NULL;
}

static struct record *lookup(struct table *t, const struct tuple *key, const char *host)
{
    return t->count ? find_record(t, bucket(key, host) & t->mask, key, host) : NULL;
}

static void unlink_record(struct table *t, struct record *r)
{
    if (!r) return;
    struct record **p = &t->buckets[r->slot];
    while (*p != r) p = &(*p)->next;
    *p = r->next;
    if (r->older) r->older->newer = r->newer;
    else t->first = r->newer;
    if (r->newer) r->newer->older = r->older;
    else t->last = r->older;
    t->count--;
}

static void discard(struct table *t, struct record *r)
{
    unlink_record(t, r);
    free(r);
}

static void insert(struct table *t, const struct tuple *key, const char *host,
                   double now, double ttl, uint32_t seq, const void *data, size_t len)
{
    unsigned slot = bucket(key, host) & t->mask;
    struct record *r = find_record(t, slot, key, host);
    // Keep the original eviction order even when reusing the allocation.
    // A live TCP tuple with competing hosts remains ambiguous until expiry.
    if (r && t == &names && !host && r->until > now &&
        strcmp((const char *)r->data, data)) {
        data = "-";
        len = 2;
    }
    if (r) {
        unlink_record(t, r);
        if (r->len < len) { free(r); r = NULL; }
    }
    unsigned limit = t == &names ? 8192 : (t == &pending ? 2048 : 128);
    if (t->count >= limit) discard(t, t->first);
    if (!r) r = malloc(sizeof(*r) + len);
    if (!r) return;
    r->key = *key;
    r->until = now + ttl;
    r->seq = seq;
    r->len = len;
    memcpy(r->data, data, len);
    r->slot = slot;
    r->next = t->buckets[r->slot];
    t->buckets[r->slot] = r;
    r->older = t->last;
    r->newer = NULL;
    if (t->last) t->last->newer = r;
    else t->first = r;
    t->last = r;
    t->count++;
}

static void dns(const byte *data, size_t n, struct tuple key, double now)
{
    bool reply = key.sp == 53;
    char name[254];
    size_t p;
    unsigned kind;
    if (!dns_question(data, n, reply, name, &kind, &p)) return;
    if (reply) {
        byte tmp[16];
        memcpy(tmp, key.src, 16);
        memcpy(key.src, key.dst, 16);
        memcpy(key.dst, tmp, 16);
        key.sp = key.dp;
    }
    key.id = word(data);
    key.dp = kind;
    if (!reply) {
        insert(&pending, &key, name, now, 5, 0, name, strlen(name) + 1);
        return;
    }
    struct record *request = lookup(&pending, &key, name);
    if (!request) return;

    // Validate all answers before consuming the request or emitting any hint.
    // Keep this scratch space off the small stacks of embedded libc builds.
    static struct answer answers[128];
    int count = dns_answers(data, n, p, name, kind, answers);
    if (count < 0) return;
    bool live = request->until >= now;
    discard(&pending, request);
    if (!live) return;
    key.id = key.sp = key.dp = 0;
    for (int i = 0; i < count; i++) {
        struct answer *a = &answers[i];
        memcpy(key.dst, a->target.ip, 16);
        // A and AAAA can be queried over either address family.
        key.id = kind;
        insert(&names, &key, name, now, a->ttl, 0, name, strlen(name) + 1);
    }
}

static bool tls_host(const byte *data, size_t n, char host[254])
{
    if (n < 44 || data[0] != 22 || data[1] != 3 || data[5] != 1) return false;
    size_t end = 9 + (dword(data + 5) & 0xffffff);
    size_t record = 5 + word(data + 3);
    if (end > record || record > n) return false;
    size_t p = 44 + data[43];
    if (p + 2 > end) return false;
    p += 2 + word(data + p);
    if (p + 1 > end) return false;
    p += 1 + data[p];
    if (p + 2 > end || p + 2 + word(data + p) != end) return false;
    p += 2;
    bool found = false;
    while (p < end) {
        if (p + 4 > end) return false;
        unsigned type = word(data + p), len = word(data + p + 2);
        p += 4;
        if (p + len > end || type == 0xfe0d) return false; // ECH cover name
        if (!type) {
            if (found || len < 6 || word(data + p) != len - 2 || data[p+2] ||
                word(data + p + 3) != len - 5 || !hostname(host, data + p + 5, len - 5)) return false;
            found = true;
        }
        p += len;
    }
    return found;
}

static bool space(byte c)
{
    return c == ' ' || (c >= 9 && c <= 13);
}

static bool http_host(const byte *data, size_t n, char host[254])
{
    size_t p = 0;
    while (p < n && data[p] >= 'A' && data[p] <= 'Z') p++;
    if (!p || p + 2 > n || data[p] != ' ' || data[p+1] != '/') return false;
    p += 2;
    while (p < n && !space(data[p])) p++;
    if (p + 11 > n || memcmp(data + p, " HTTP/1.", 8) ||
        (data[p+8] != '0' && data[p+8] != '1') || memcmp(data + p + 9, "\r\n", 2)) return false;
    p += 11;
    bool found = false;
    while (p + 2 <= n) {
        size_t end = p;
        while (end + 2 <= n && (data[end] != '\r' || data[end+1] != '\n')) end++;
        if (end + 2 > n) return false;
        if (end == p) return found;
        const byte *s = data + p;
        size_t len = end - p;
        p = end + 2;
        if (len < 5 || (s[0] | 32) != 'h' || (s[1] | 32) != 'o' ||
            (s[2] | 32) != 's' || (s[3] | 32) != 't' || s[4] != ':') continue;
        if (found) return false;
        s += 5;
        len -= 5;
        while (len && space(*s)) { s++; len--; }
        while (len && space(s[len-1])) len--;
        const byte *colon = memchr(s, ':', len);
        if (colon) {
            size_t offset = (size_t)(colon - s);
            if (len - offset < 2 || len - offset > 6) return false;
            for (size_t i = offset + 1; i < len; i++)
                if (s[i] < '0' || s[i] > '9') return false;
            len = offset;
        }
        if (!hostname(host, s, len)) return false;
        found = true;
    }
    return false;
}

void observe_packet(const byte *raw, size_t n, double now, bool allow_dns)
{
    struct tuple key = {0};
    size_t p, end;
    unsigned proto;
    if (n > CAPTURE) n = CAPTURE;
    if (n >= 20 && raw[0] == 0x45 && !(word(raw + 6) & 0x3fff)) {
        key.family = AF_INET;
        memcpy(key.src, raw + 12, 4);
        memcpy(key.dst, raw + 16, 4);
        proto = raw[9];
        p = 20;
        end = word(raw + 2);
    } else if (n >= 40 && (raw[0] >> 4) == 6) {
        key.family = AF_INET6;
        memcpy(key.src, raw + 8, 16);
        memcpy(key.dst, raw + 24, 16);
        proto = raw[6];
        p = 40;
        end = 40 + word(raw + 4);
    } else return;
    if (p + 8 > n || p + 8 > end) return;
    key.sp = word(raw + p);
    key.dp = word(raw + p + 2);
    if (!key.sp || !key.dp) return;
    if (proto == 17 && allow_dns && (key.sp == 53 || key.dp == 53)) {
        if (end <= n && p + word(raw + p + 4) == end)
            dns(raw + p + 8, end - p - 8, key, now);
        return;
    }
    if (proto != 6 || p + 20 > n || p + 20 > end) return;
    if (raw[p+13] & 2) {
        discard(&names, lookup(&names, &key, NULL));
        discard(&partial, lookup(&partial, &key, NULL));
        return;
    }
    unsigned hlen = (raw[p+12] >> 4) * 4;
    if (hlen < 20 || p + hlen >= end || p + hlen >= n) return;
    const byte *payload = raw + p + hlen;
    size_t len = (n < end ? n : end) - p - hlen;
    char host[254];
    if (key.dp == 443 || key.dp == 8443 || key.dp == 9443) {
        uint32_t seq = dword(raw + p + 4);
        struct record *r = lookup(&partial, &key, NULL);
        byte joined[2 * CAPTURE];
        if (r && r->until > now && r->seq == seq) {
            memcpy(joined, r->data, r->len);
            memcpy(joined + r->len, payload, len);
            len += r->len;
            payload = joined;
        }
        discard(&partial, r);
        if (len < 6 || payload[0] != 22 || payload[1] != 3 || payload[5] != 1) return;
        size_t record = 5 + word(payload + 3);
        if (len < record && record <= CAPTURE && end <= n) {
            seq += (uint32_t)(end - p - hlen);
            insert(&partial, &key, NULL, now, 2, seq, payload, len);
            return;
        }
        if (!tls_host(payload, len, host)) return;
    } else if (!http_host(payload, len, host)) return;
    insert(&names, &key, NULL, now, 120, 0, host, strlen(host) + 1);
}

static void expire(struct table *t, double now)
{
    struct record *next;
    for (struct record *r = t->first; r; r = next) {
        next = r->newer;
        if (r->until <= now) discard(t, r);
    }
}

bool observe_snapshot(FILE *out, const char *token, double now)
{
    expire(&pending, now);
    expire(&partial, now);
    if (fprintf(out, "[\"%s\",%.17g,[", token, now) < 0) return false;
    struct record *next;
    for (struct record *r = names.first; r; r = next) {
        next = r->newer;
        if (r->until <= now) { discard(&names, r); continue; }
        char src[40], dst[40];
        const struct tuple *k = &r->key;
        int dest = k->sp ? k->family : (k->id == 1 ? AF_INET : AF_INET6);
        if (!expand_address(src, k->src, k->family) || !expand_address(dst, k->dst, dest)) return false;
        if (fprintf(out, "%s[\"%s\",\"%s\",\"%s\",%.17g,%u,%u]",
                    r == names.first ? "" : ",", src, (char *)r->data, dst,
                    r->until, k->sp, k->dp) < 0) return false;
    }
    return fputs("]]", out) >= 0;
}

void observe_reset(void)
{
    while (pending.first) discard(&pending, pending.first);
    while (partial.first) discard(&partial, partial.first);
    while (names.first) discard(&names, names.first);
}
