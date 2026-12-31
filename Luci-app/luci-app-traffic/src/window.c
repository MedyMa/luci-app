// SPDX-License-Identifier: Apache-2.0
// Group the classifier's TSV without building a Python object per delta.
// The caller owns the snapshots, clock checks, source proofs and publication.
#define _GNU_SOURCE
#include "observe.h"
#include <inttypes.h>
#include <stdlib.h>

#define SAFE (UINT64_C(1) << 53)
#define SLOTS 2048
#define ROWS 2049
#define EQ(a,b) (strcmp((a),(b)) == 0)

typedef int (*owner_fn)(const char *);
typedef uint64_t counts[6];

// Wire order shared with window.PPE_ORDER. The last two fields are vetoes,
// never part of a committed snapshot. Keep cumulative values unsigned,
// including counters above INT64_MAX.
enum { PPE_COUNT = 3, PPE_VALUES = 18, PPE_FIELDS = PPE_VALUES + 2 };
static const char *const ppe_fields[PPE_FIELDS] = {
    "mib_read_bytes", "mib_read_packets", "ct_written_bytes", "ct_written_packets",
    "bridge_bytes", "bridge_packets", "discarded_bytes", "discarded_packets",
    "unowned_bytes", "unowned_packets", "prefill_bytes", "prefill_packets",
    "no_ct_bytes", "no_ct_packets", "unknown_loss_events", "read_error",
    "stale_owner_events", "baseline_rejected", "paused", "quarantine"
};

static bool ppe_consistent(const uint64_t *row)
{
    // Subtract from the budget instead of summing potentially overflowing
    // counters. Compare bytes and packets independently on each engine.
    for (unsigned i = 0; i < 2; i++) {
        uint64_t left = row[6+i];
        for (unsigned j = 8; j <= 12; j += 2) {
            if (left < row[j+i]) return false;
            left -= row[j+i];
        }
        if (left) return false;
        left = row[i];
        for (unsigned j = 2; j <= 6; j += 2) {
            if (left < row[j+i]) return false;
            left -= row[j+i];
        }
    }
    return true;
}

static bool ppe_counter(const char *value, uint64_t *result)
{
    if (!value || !*value) return false;
    uint64_t n = 0;
    for (unsigned i = 0; value[i]; i++) {
        unsigned digit = (unsigned char)value[i] - '0';
        if (i >= 20 || digit > 9 || n > UINT64_MAX / 10 ||
            (n == UINT64_MAX / 10 && digit > UINT64_MAX % 10)) return false;
        n = n * 10 + digit;
    }
    *result = n;
    return true;
}

static bool singleton(const char *raw, const char *key)
{
    const char *p = strstr(raw, key);
    return p && !strstr(p + strlen(key), key);
}

// Parse the same single read on both paths. A format we do not understand
// goes back to the reference parser, never a second debugfs sample.
static int parse_ppe(char *raw, size_t len, uint64_t *out, size_t count, uint64_t *epoch)
{
    static const char prefix[] = "experimental_enabled=1\n";
    static const char poll[] = "poll_active_owned_slots_total=";
    static const char enabled[] = " poll_enabled=1";
    if (count != PPE_COUNT * PPE_VALUES || len > 32768 || len < sizeof(prefix)-1 ||
        raw[len-1] != '\n' || memcmp(raw, prefix, sizeof(prefix)-1)) return 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = raw[i];
        if (c > 126 || (c < 32 && c != '\n' && c != '\t')) return 0;
    }
    raw[len-1] = 0;
    if (epoch && (!singleton(raw, "experimental_enabled=") ||
                  !singleton(raw, "poll_enabled=") || !singleton(raw, poll))) return 0;
    bool active = false;
    unsigned metadata = 0;
    unsigned seen[PPE_COUNT] = {0};
    while (raw) {
        char *line = strsep(&raw, "\n");
        // Mirror window.ppe_account_epoch. Only a fully absent trio means
        // a legacy ledger. Never turn malformed metadata into epoch zero.
        if (epoch && strstr(line, "ipv6_account_")) {
            static const char stamp[] = "ipv6_account_epoch=";
            unsigned bit;
            if (!strncmp(line, stamp, sizeof(stamp)-1)) {
                const char *value = line + sizeof(stamp)-1;
                if (*value == '0' || !ppe_counter(value, epoch)) return 0;
                bit = 1;
            } else if (EQ(line, "ipv6_account_engines=3")) bit = 2;
            else if (EQ(line, "ipv6_account_polling=1")) bit = 4;
            else return 0;
            if (metadata & bit) return 0;
            metadata |= bit;
            continue;
        }
        if (!strncmp(line, poll, sizeof(poll)-1) && strlen(line) >= sizeof(enabled)-1 &&
            EQ(line + strlen(line) - (sizeof(enabled)-1), enabled)) active = true;
        if (strncmp(line, "ppe=", 4)) continue;
        char *fields = line, *id = strsep(&fields, " \t") + 4;
        if (*id < '0' || *id >= '0' + PPE_COUNT || id[1]) return 0;
        unsigned engine = *id - '0';
        while (fields) {
            char *value = strsep(&fields, " \t"), *key = strsep(&value, "=");
            for (unsigned j = 0; j < PPE_FIELDS; j++) {
                if (*key != *ppe_fields[j] || !EQ(key, ppe_fields[j])) continue;
                uint64_t n;
                if ((seen[engine] & (1u << j)) || !ppe_counter(value, &n)) return 0;
                if (j < PPE_VALUES) out[engine * PPE_VALUES + j] = n;
                else if (n) return 0;
                seen[engine] |= 1u << j;
                break;
            }
        }
    }
    for (unsigned i = 0; i < PPE_COUNT; i++)
        if (seen[i] != (1u << PPE_FIELDS) - 1 || !ppe_consistent(out + i * PPE_VALUES)) return 0;
    return active && (!metadata || metadata == 7);
}

TRAFFIC_API int traffic_ppe(char *raw, size_t len, uint64_t *out, size_t count)
{
    return parse_ppe(raw, len, out, count, NULL);
}

// Extended ABI appends one u64 without changing the original row stride.
TRAFFIC_API int traffic_ppe_snapshot(char *raw, size_t len, uint64_t *out, size_t count)
{
    if (!raw || !out || count != PPE_COUNT * PPE_VALUES + 1) return 0;
    out[count-1] = 0;
    return parse_ppe(raw, len, out, count-1, out + count-1);
}

// Rows are in the caller's engine order, old snapshot followed by new.
// Never subtract cumulative counters as signed numbers. A CT write can
// settle bytes from an earlier scan, so only the final two columns of
// each row may be negative. The fourth row holds the totals.
enum { PPE_DELTA = PPE_VALUES + 2, PPE_SNAPSHOT = PPE_VALUES * PPE_COUNT };
TRAFFIC_API int traffic_ppe_delta(const uint64_t *snap, size_t count, int64_t *rows, size_t room)
{
    if (!snap || !rows || count != 2 * PPE_SNAPSHOT || room != (PPE_COUNT+1) * PPE_DELTA)
        return 0;
    int64_t *total = rows + PPE_COUNT * PPE_DELTA;
    memset(total, 0, PPE_DELTA * sizeof(*total));
    for (unsigned i = 0; i < PPE_COUNT; i++) {
        const uint64_t *old = snap + i * PPE_VALUES, *now = old + PPE_SNAPSHOT;
        int64_t *change = rows + i * PPE_DELTA;
        for (unsigned k = 0; k < PPE_VALUES; k++) {
            if (now[k] < old[k]) return -1;
            uint64_t delta = now[k] - old[k];
            // Let the unbounded reference implementation resolve precedence
            // between out-of-range counters and resets on a later engine.
            if (delta >= SAFE) return 0;
            change[k] = (int64_t)delta;
        }
        // Each operand is < 2^53. Both the per-engine difference and
        // sum over the three engines fit in int64_t with room to spare.
        for (unsigned k = 0; k < 2; k++) {
            int64_t gap = change[k] - change[2+k] - change[4+k] - change[6+k];
            if (gap <= -(int64_t)SAFE || gap >= (int64_t)SAFE) return -2;
            change[PPE_VALUES+k] = gap;
        }
        for (unsigned k = 0; k < PPE_DELTA; k++) total[k] += change[k];
    }
    for (unsigned k = 0; k < PPE_DELTA; k++)
        if (total[k] <= -(int64_t)SAFE || total[k] >= (int64_t)SAFE) return -2;
    return 1;
}

struct owner {
    struct owner *next;
    int id;
    char ip[46];
};

struct group {
    struct group *next;
    unsigned order;
    counts values;
    char key[];
};

struct window {
    struct owner *owners[SLOTS];
    struct group *buckets[SLOTS], *items[ROWS];
    unsigned n;
    counts sums, omitted;
};

static int lookup(struct window *w, const char *ip, owner_fn resolve)
{
    if (strlen(ip) >= sizeof(((struct owner *)NULL)->ip)) return -1;
    unsigned slot = hash_key(ip) % SLOTS;
    for (struct owner *p = w->owners[slot]; p; p = p->next)
        if (EQ(p->ip, ip)) return p->id;
    struct owner *p = malloc(sizeof(*p));
    if (!p) return -1;
    strcpy(p->ip, ip);
    p->id = resolve(ip);
    p->next = w->owners[slot];
    w->owners[slot] = p;
    return p->id;
}

static bool number(const char *s, uint64_t *result)
{
    uint64_t n = 0;
    if (!*s) return false;
    while (*s) {
        if (*s < '0' || *s > '9') return false;
        n = n * 10 + (*s++ - '0');
        if (n >= SAFE) return false;
    }
    *result = n;
    return true;
}

static void add(counts totals, const counts values)
{
    for (int i = 0; i < 6; i++) totals[i] += values[i];
}

static void credits(char **tags, counts values)
{
    counts extra = {0};
    for (int i = 2; i < 6; i++)
        if (strlen(tags[i-2]) > 16 || !number(tags[i-2], &extra[i])) return;
    if (extra[2]+extra[4] <= values[0] && extra[3]+extra[5] <= values[1])
        add(values, extra);
}

static bool protocol(const char *s)
{
    return EQ(s, "tcp") || EQ(s, "udp") || EQ(s, "icmp") || EQ(s, "icmpv6") ||
           EQ(s, "sctp") || EQ(s, "gre") || EQ(s, "udplite") || EQ(s, "dccp");
}

static bool collect(struct window *w, char **v, unsigned n, owner_fn resolve, bool enabled)
{
    counts values = {0};
    if (!number(v[6], &values[0]) || !number(v[7], &values[1])) return false;
    if (enabled && n == 12) credits(v + 8, values);
    add(w->sums, values);
    if (w->sums[0] >= SAFE || w->sums[1] >= SAFE) return false;
    if (EQ(v[2], "overflow")) {
        add(w->omitted, values);
        return true;
    }

    int owner = lookup(w, v[0], resolve);
    if (owner < 0) return false;
    char site[254], upper[64];
    site[0] = 0;
    if (owner && *v[4] && !hostname(site, (unsigned char *)v[4], strlen(v[4]))) return false;
    const char *app = owner && EQ(v[2], "app") ? v[3] : "";
    // Long or empty labels use the Unicode-aware Python reference.
    if (strlen(app) > 96 || (owner && EQ(v[2], "app") && !*app)) return false;
    size_t len = strlen(v[1]);
    if (len >= sizeof(upper)) return false;
    for (size_t i = 0; i <= len; i++) {
        unsigned char c = v[1][i];
        if (c > 127) return false;
        upper[i] = (char)(c >= 'a' && c <= 'z' ? c - 32 : c);
    }
    const char *proto = EQ(v[2], "transport") ? v[3] : upper;
    if (EQ(v[2], "transport") && strlen(proto) > 48) return false;
    const char *transport = enabled && protocol(v[1]) ? v[1] : "";
    char key[1152];
    // Build the same tab-separated key without a variadic format scan per row.
    char id[12], *start = id + sizeof(id);
    *--start = 0;
    unsigned value = (unsigned)owner;
    do { *--start = (char)('0' + value % 10); } while ((value /= 10));
    const char *parts[] = {start, app, site, proto, owner ? v[5] : "unconfirmed", transport};
    size_t size = 0;
    for (unsigned i = 0; i < sizeof(parts) / sizeof(parts[0]); i++) {
        size_t length = strlen(parts[i]);
        if (length >= sizeof(key) - size) return false;
        memcpy(key + size, parts[i], length);
        size += length;
        key[size++] = '\t';
    }
    key[--size] = 0;
    unsigned slot = hash_bytes(2166136261u, key, size) % SLOTS;
    for (struct group *g = w->buckets[slot]; g; g = g->next) {
        if (EQ(g->key, key)) {
            add(g->values, values);
            return true;
        }
    }
    if (w->n >= ROWS) return false;
    struct group *g = malloc(sizeof(*g) + size + 1);
    if (!g) return false;
    memcpy(g->key, key, size + 1);
    memcpy(g->values, values, sizeof(values));
    g->order = w->n;
    w->items[w->n++] = g;
    g->next = w->buckets[slot];
    w->buckets[slot] = g;
    return true;
}

static int descending(const void *a, const void *b)
{
    const struct group *x = *(struct group *const *)a, *y = *(struct group *const *)b;
    uint64_t sx = x->values[0] + x->values[1], sy = y->values[0] + y->values[1];
    if (sx != sy) return sx < sy ? 1 : -1;
    return (int)x->order - (int)y->order;
}

// Keep the worst retained group at the root. Swapping pointers keeps
// every group reachable exactly once for cleanup, even on output failure.
static void sift(struct group **items, unsigned n, unsigned i)
{
    struct group *g = items[i];
    for (unsigned child = 2*i+1; child < n; child = 2*i+1) {
        if (child+1 < n && descending(&items[child], &items[child+1]) < 0) child++;
        if (descending(&g, &items[child]) >= 0) break;
        items[i] = items[child];
        i = child;
    }
    items[i] = g;
}

static void retain(struct window *w, unsigned n)
{
    if (n && n < w->n) {
        for (unsigned i = n/2; i; i--) sift(w->items, n, i-1);
        for (unsigned i = n; i < w->n; i++) {
            if (descending(&w->items[i], &w->items[0]) >= 0) continue;
            struct group *g = w->items[i];
            w->items[i] = w->items[0];
            w->items[0] = g;
            sift(w->items, n, 0);
        }
    }
    qsort(w->items, n, sizeof(*w->items), descending);
}

static bool emit(char **out, size_t *left, const char *key, const counts c)
{
    int n = snprintf(*out, *left, "%s\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64
                     "\t%" PRIu64 "\t%" PRIu64 "\t%" PRIu64 "\n",
                     key, c[0], c[1], c[2], c[3], c[4], c[5]);
    if (n < 0 || (size_t)n >= *left) return false;
    *out += n;
    *left -= n;
    return true;
}

// Reject the entire fast path on unsupported input. Nothing is published
// until Python checks the directional totals again after decoding these rows.
TRAFFIC_API int traffic_window(owner_fn resolve, int enabled, unsigned limit, char *out, size_t left)
{
    FILE *stream = fopen("window.tsv", "re");
    if (!stream) return 0;
    struct window *w = calloc(1, sizeof(*w));
    if (!w) { fclose(stream); return 0; }
    unsigned rows = 0;
    bool done = false;
    int ok = 0;
    char line[1026];
    while (fgets(line, sizeof(line), stream)) {
        size_t len = strlen(line);
        if (done || !len || len > 1024 || line[len-1] != '\n' ||
            strchr(line, '\r') || !valid_utf8(line)) goto end;
        line[len-1] = 0;
        char *v[12], *p = line;
        unsigned n = 0;
        while (p) {
            if (n == 12) goto end;
            v[n++] = strsep(&p, "\t");
        }
        if (EQ(v[0], "#totals")) {
            uint64_t up, down;
            if (n != 3 || !number(v[1], &up) || !number(v[2], &down) ||
                up != w->sums[0] || down != w->sums[1]) goto end;
            done = true;
        } else if (++rows > ROWS || n < 8 || !collect(w, v, n, resolve, enabled)) goto end;
    }
    if (!done || ferror(stream)) goto end;
    retain(w, limit < w->n ? limit : w->n);
    for (unsigned i = 0; i < w->n; i++) {
        struct group *g = w->items[i];
        if (i >= limit) add(w->omitted, g->values);
        else if (!emit(&out, &left, g->key, g->values)) goto end;
    }
    ok = emit(&out, &left, "#omitted", w->omitted) && emit(&out, &left, "#totals", w->sums);
end:
    for (unsigned i = 0; i < w->n; i++) free(w->items[i]);
    for (unsigned i = 0; i < SLOTS; i++) {
        while (w->owners[i]) {
            struct owner *p = w->owners[i];
            w->owners[i] = p->next;
            free(p);
        }
    }
    free(w);
    fclose(stream);
    return ok;
}
