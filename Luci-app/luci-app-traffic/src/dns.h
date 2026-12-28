// SPDX-License-Identifier: Apache-2.0
#ifndef TRAFFIC_DNS_H
#define TRAFFIC_DNS_H
#include "observe.h"

typedef unsigned char byte;

static uint16_t word(const byte *p)
{
    return (uint16_t)((unsigned)p[0] << 8 | p[1]);
}

static uint32_t dword(const byte *p)
{
    return (uint32_t)word(p) << 16 | word(p + 2);
}

static bool dns_name(const byte *data, size_t n, size_t *pos, char name[254])
{
    byte raw[253];
    size_t p = *pos, stop = 0, used = 0;
    for (int hop = 0; hop < 128 && p < n; hop++) {
        unsigned len = data[p];
        if (!len) {
            *pos = stop ? stop : p + 1;
            return hostname(name, raw, used);
        }
        if (len >= 192) {
            if (p + 2 > n) return false;
            size_t redirect = word(data + p) & 0x3fff;
            if (redirect >= p) return false;
            if (!stop) stop = p + 2;
            p = redirect;
            continue;
        }
        if (len > 63 || p + len + 1 > n || used + !!used + len > sizeof(raw) ||
            memchr(data + p + 1, '.', len)) return false;
        if (used) raw[used++] = '.';
        memcpy(raw + used, data + p + 1, len);
        used += len;
        p += 1 + len;
    }
    return false;
}

struct answer {
    char owner[254];
    union { char alias[254]; byte ip[16]; } target;
    uint32_t ttl;
    bool cname;
};

static bool dns_question(const byte *data, size_t n, bool reply,
                         char name[254], unsigned *type, size_t *pos)
{
    if (n < 12 || (word(data + 2) & 0xfa0f) != (reply ? 0x8000 : 0) ||
        word(data + 4) != 1 || word(data + 6) > 128) return false;
    size_t p = 12;
    if (!dns_name(data, n, &p, name) || p + 4 > n || word(data + p + 2) != 1) return false;
    unsigned kind = word(data + p);
    if (kind != 1 && kind != 28) return false;
    p += 4;
    *type = kind;
    *pos = p;
    return true;
}

// Validate the entire response before emitting a hint. Return only matching
// addresses, in wire order, with the lifetime of the shortest link applied.
// Each caller owns one scratch slot per answer (at most 128, off stack).
static int dns_answers(const byte *data, size_t n, size_t p, const char *name,
                       unsigned kind, struct answer *answers)
{
    unsigned count = 0;
    for (unsigned i = 0; i < word(data + 6); i++) {
        struct answer *a = &answers[count];
        if (!dns_name(data, n, &p, a->owner) || p + 10 > n || word(data + p + 2) != 1) return -1;
        unsigned type = word(data + p), size = word(data + p + 8);
        a->ttl = dword(data + p + 4);
        p += 10;
        size_t end = p + size;
        if (end > n) return -1;
        if (type == 5) {
            if (!dns_name(data, n, &p, a->target.alias) || p != end) return -1;
            for (unsigned j = 0; j < count; j++)
                if (answers[j].cname && !strcmp(answers[j].owner, a->owner)) return -1;
            a->cname = true;
            count++;
        } else if (type == kind && size == (type == 1 ? 4 : 16)) {
            a->cname = false;
            memset(a->target.ip, 0, 16);
            memcpy(a->target.ip, data + p, size);
            count++;
        }
        p = end;
    }
    const char *target = name;
    unsigned lifetime = 600;
    for (unsigned links = 0; ; links++) {
        unsigned i;
        for (i = 0; i < count; i++)
            if (answers[i].cname && !strcmp(answers[i].owner, target)) break;
        if (i == count) break;
        if (links == 16) return -1;
        target = answers[i].target.alias;
        if (answers[i].ttl < lifetime) lifetime = answers[i].ttl;
    }
    char canonical[254];
    strcpy(canonical, target);
    unsigned used = 0;
    for (unsigned i = 0; i < count; i++) {
        struct answer *a = &answers[i];
        if (a->cname || strcmp(a->owner, canonical)) continue;
        if (used != i) memcpy(answers[used].target.ip, a->target.ip, 16);
        answers[used++].ttl = a->ttl < lifetime ? a->ttl : lifetime;
    }
    return (int)used;
}
#endif
