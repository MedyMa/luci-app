// SPDX-License-Identifier: Apache-2.0
#ifndef TRAFFIC_OBSERVE_H
#define TRAFFIC_OBSERVE_H

#include <arpa/inet.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define TRAFFIC_API __attribute__((visibility("default")))

// A malformed label must also invalidate the native scan when its group
// would be omitted. Python text readers validate the whole input stream.
static inline bool valid_utf8(const char *text)
{
    const unsigned char *p = (const unsigned char *)text;
    while (*p) {
        unsigned c = *p++;
        if (c < 128) continue;
        if (c < 0xc2 || c > 0xf4 || (c == 0xe0 && *p < 0xa0) ||
            (c == 0xed && *p >= 0xa0) || (c == 0xf0 && *p < 0x90) ||
            (c == 0xf4 && *p >= 0x90)) return false;
        unsigned more = c < 0xe0 ? 1 : (c < 0xf0 ? 2 : 3);
        while (more--) if ((*p++ & 0xc0) != 0x80) return false;
    }
    return true;
}

static inline uint32_t hash_bytes(uint32_t hash, const void *bytes, size_t n)
{
    const unsigned char *p = bytes;
    while (n--)
        hash = (hash ^ *p++) * 16777619u;
    return hash;
}

static inline uint32_t hash_key(const char *key)
{
    return hash_bytes(2166136261u, key, strlen(key));
}

// Keep the same fully expanded keys used by observations.address and AWK.
static inline bool expand_address(char out[40], const unsigned char ip[16], int family)
{
    if (family == AF_INET)
        return inet_ntop(AF_INET, ip, out, 40) != NULL;
    static const char hex[] = "0123456789abcdef";
    for (int i = 0; i < 16; i++) {
        if (i && !(i & 1)) *out++ = ':';
        *out++ = hex[ip[i] >> 4];
        *out++ = hex[ip[i] & 15];
    }
    *out = 0;
    return true;
}

// Validate the entire wire string, including any embedded NUL, before
// using a name as a lookup key or writing it without JSON escapes.
static inline bool hostname(char out[254], const unsigned char *src, size_t len)
{
    if (len && src[len-1] == '.') len--;
    if (!len || len > 253) return false;
    bool dot = false, numeric = true;
    size_t label = 0;
    for (size_t i = 0; i < len; i++) {
        unsigned c = src[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c == '.') {
            if (!label || out[i-1] == '-') return false;
            label = 0;
            dot = numeric = true;
        } else {
            if (c < '0' || c > '9') {
                if (!(c >= 'a' && c <= 'z') && !(c == '-' && label)) return false;
                numeric = false;
            }
            if (++label > 63) return false;
        }
        out[i] = (char)c;
    }
    out[len] = 0;
    return dot && label && !numeric && out[len-1] != '-';
}

#endif
