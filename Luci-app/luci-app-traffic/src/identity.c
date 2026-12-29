// SPDX-License-Identifier: Apache-2.0
// Read only the collector's current round. The receipt acknowledges which
// private projections may be consumed. Never rewrite the canonical name map.
#define _GNU_SOURCE
#include "dns.h"
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define MAX_HINTS (50000u + 8192u + 8192u)
#define MAX_LINE 4096

struct entry {
    struct entry *next, *order;
    unsigned index;
    bool scoped, known, wanted;
    char key[];
};

struct table {
    unsigned size, count;
    struct entry **buckets, *first, *last;
};

static bool init(struct table *t, unsigned capacity)
{
    t->size = 64;
    while (t->size < capacity) t->size *= 2;
    t->buckets = calloc(t->size, sizeof(*t->buckets));
    return t->buckets != NULL;
}

static void release(struct table *t)
{
    while (t->first) {
        struct entry *item = t->first;
        t->first = item->order;
        free(item);
    }
    free(t->buckets);
}

static struct entry *find(struct table *t, const char *key, bool create)
{
    size_t len = strlen(key);
    unsigned hash = hash_bytes(2166136261u, key, len);
    struct entry **slot = t->buckets + (hash & (t->size - 1));
    for (struct entry *item = *slot; item; item = item->next)
        if (!strcmp(item->key, key)) return item;
    if (!create) return NULL;
    /* Pins can outlive almost the entire DNS set. Grow by distinct keys,
     * keeping first-seen order intact for the resolution queue. */
    if (t->count == t->size) {
        unsigned size = 2 * t->size;
        struct entry **buckets = calloc(size, sizeof(*buckets));
        if (!buckets) return NULL;
        for (struct entry *p = t->first; p; p = p->order) {
            unsigned bin = hash_key(p->key) & (size - 1);
            p->next = buckets[bin];
            buckets[bin] = p;
        }
        free(t->buckets);
        t->buckets = buckets;
        t->size = size;
        slot = buckets + (hash & (size - 1));
    }
    struct entry *item = malloc(sizeof(*item) + len + 1);
    if (!item) return NULL;
    *item = (struct entry){0};
    memcpy(item->key, key, len + 1);
    item->next = *slot;
    *slot = item;
    if (t->last) t->last->order = item;
    else t->first = item;
    t->last = item;
    t->count++;
    return item;
}

static bool timely(double deadline)
{
    struct timespec ts;
    return !clock_gettime(CLOCK_MONOTONIC, &ts) && ts.tv_sec + ts.tv_nsec / 1e9 < deadline;
}

static FILE *file_at(int dir, const char *name, bool output)
{
    int flags = O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW;
    flags |= output ? O_WRONLY | O_CREAT | O_TRUNC : O_RDONLY;
    int fd = openat(dir, name, flags, 0600);
    struct stat st;
    if (fd < 0) return NULL;
    FILE *f = NULL;
    if (!fstat(fd, &st) && S_ISREG(st.st_mode)) f = fdopen(fd, output ? "w" : "r");
    if (!f) close(fd);
    return f;
}

static bool finish(FILE **file)
{
    if (!*file) return true;
    FILE *f = *file;
    *file = NULL;
    int failed = ferror(f);
    return fclose(f) == 0 && !failed;
}

static bool complete(char *line)
{
    size_t len = strlen(line);
    return len && line[len-1] == '\n' && !strchr(line, '\r') && valid_utf8(line);
}

static bool expand(const char *s, char out[40])
{
    int family = strchr(s, ':') ? AF_INET6 : AF_INET;
    unsigned char ip[16] = {0};
    return inet_pton(family, s, ip) == 1 && expand_address(out, ip, family);
}

// Resolver logs are independent of the passive observer's request table.
// Python owns the cursor, timestamps and expiry policy. A negative return
// discards the entire output buffer and replays the original input in Python.
TRAFFIC_API int traffic_adguard(const byte *data, size_t n, const char *ip,
                                const char *qh, char *out, size_t capacity)
{
    char src[40], host[254], name[254];
    size_t p;
    unsigned kind;
    if (n > 65536 || !expand(ip, src)) return -1;
    if (!hostname(host, (const byte *)qh, strlen(qh)) ||
        !dns_question(data, n, true, name, &kind, &p) || strcmp(host, name)) return 0;
    unsigned total = word(data + 6);
    if (!total) return 0;
    struct answer *answers = malloc(total * sizeof(*answers));
    if (!answers) return -1;
    int count = dns_answers(data, n, p, name, kind, answers);
    int used = 0;
    for (int i = 0; i < count; i++) {
        char dst[40];
        if (!expand_address(dst, answers[i].target.ip, kind == 1 ? AF_INET : AF_INET6)) {
            used = -1;
            break;
        }
        int len = snprintf(out + used, capacity - used, "%s\t%s\t%s\t%u\n",
                           src, name, dst, (unsigned)answers[i].ttl);
        if (len <= 0 || (size_t)len >= capacity - used) {
            used = -1;
            break;
        }
        used += len;
    }
    free(answers);
    return used;
}

static char *token(char **cursor)
{
    char *s = *cursor;
    if (!s) return NULL;
    s += strspn(s, " \t");
    if (!*s) return NULL;
    *cursor = s;
    return strsep(cursor, " \t");
}

static int dnsmasq_line(char *line, struct table *queries, char (*clients)[40],
                        char *out, size_t capacity)
{
    char *serial = NULL, *peer = NULL, *marker;
    while ((marker = token(&line))) {
        bool query4 = !strcmp(marker, "query[a]");
        bool query = query4 || !strcmp(marker, "query[aaaa]");
        if (!query && strcmp(marker, "cached") && strcmp(marker, "reply")) {
            serial = peer;
            peer = marker;
            continue;
        }
        char *raw = token(&line), *verb = token(&line), *ip = token(&line);
        char host[254], addr[40];
        if (!ip || strcmp(verb, query ? "from" : "is") ||
            !hostname(host, (const byte *)raw, strlen(raw))) return 0;
        // Ignore non-address answers (CNAME, NXDOMAIN, etc.). Unusual
        // address spellings are left to the Python ipaddress implementation.
        if (!expand(ip, addr)) {
            if (!query && (!strcmp(ip, "<cname>") || !strcmp(ip, "nxdomain") ||
                           !strcmp(ip, "nodata") || !strcmp(ip, "nodata-ipv4") ||
                           !strcmp(ip, "nodata-ipv6"))) return 0;
            return -1;
        }
        if (!serial || serial[strspn(serial, "0123456789")] || !strchr(peer, '/'))
            serial = peer = "";
        char key[MAX_LINE + 8];
        int family = query ? (query4 ? 4 : 6) : (strchr(addr, ':') ? 6 : 4);
        int len = snprintf(key, sizeof(key), "%s\t%s\t%s\t%d", serial, peer, host, family);
        if (len <= 0 || (size_t)len >= sizeof(key)) return -1;
        struct entry *item = find(queries, key, query);
        if (!item) return query ? -1 : 0;
        if (query) {
            if (!item->index) {
                item->index = queries->count;
                strcpy(clients[item->index - 1], addr);
            } else if (strcmp(clients[item->index - 1], addr)) {
                // A conflicting client poisons the key for the whole window.
                clients[item->index - 1][0] = 0;
            }
            return 0;
        }
        const char *src = clients[item->index - 1];
        if (!*src) return 0;
        len = snprintf(out, capacity, "%s\t%s\t%s\n", src, host, addr);
        return len > 0 && (size_t)len < capacity ? len : -1;
    }
    return 0;
}

TRAFFIC_API int traffic_dnsmasq(const char *raw, size_t n, char *out, size_t capacity)
{
    if (!n || n > 524288 || raw[n-1] != '\n') return -1;
    size_t start = n;
    unsigned lines = 0;
    // Keep the last 4096 splitlines(), including empty records. Non-ASCII
    // data or alternative line separators can change the split boundaries.
    while (start) {
        unsigned char c = raw[start-1];
        if (c == '\n') {
            if (lines == 4096) break;
            lines++;
        } else if (c == '\r') {
            if (raw[start] != '\n') return -1;
        } else if ((c < 32 && c != '\t') || c >= 128) return -1;
        start--;
    }
    struct table queries = {0};
    char (*clients)[40] = malloc(lines * sizeof(*clients));
    int used = 0;
    if (!clients || !init(&queries, lines)) {
        free(clients);
        return -1;
    }
    while (start < n) {
        const char *end = memchr(raw + start, '\n', n - start);
        size_t len = end - (raw + start);
        if (len && end[-1] == '\r') len--;
        if (len && len <= MAX_LINE) {
            char line[MAX_LINE + 1];
            for (size_t i = 0; i < len; i++) {
                char c = raw[start+i];
                line[i] = c >= 'A' && c <= 'Z' ? c + ('a' - 'A') : c;
            }
            line[len] = 0;
            int bytes = dnsmasq_line(line, &queries, clients, out + used, capacity - used);
            if (bytes < 0) { used = -1; break; }
            used += bytes;
        }
        start = (size_t)(end - raw) + 1;
    }
    release(&queries);
    free(clients);
    return used;
}

// Consume only the compact rows emitted by _save_identity this round. Each
// line holds <=256 rows. Addresses and names have already been normalized
// and cannot need JSON escaping. Defer any other encoding to Python.
static char *log_string(char **cursor)
{
    char *p = *cursor;
    if (*p != '"') return NULL;
    char *value = ++p;
    p += strcspn(p, "\"\\\r\n\t");
    if (*p != '"' || p[1] != ',') return NULL;
    *p = 0;
    *cursor = p + 2;
    return value;
}

static bool log_block(struct table *rows, char *p, unsigned *left)
{
    while (*left) {
        if (*p++ != '[') return false;
        char *src = log_string(&p);
        char *host = log_string(&p);
        char *dst = log_string(&p);
        if (!src || !host || !dst || !*src || !*host || !*dst ||
            strlen(src) > 39 || strlen(host) > 253 || strlen(dst) > 39) return false;
        size_t n = strspn(p, "0123456789.+-eE");
        if (!n || n > 32 || p[n] != ']') return false;
        p += n + 1;
        char key[352];
        int size = snprintf(key, sizeof(key), "%s\t%s\t%s\t0\t0", src, host, dst);
        if (size <= 0 || (size_t)size >= sizeof(key) || !find(rows, key, true)) return false;
        (*left)--;
        if (!*left) return !strcmp(p, "]}");
        if (*p++ != ',') return false;
        if (*p == '\n') return p[1] == 0;
    }
    return false;
}

// Keep DNS, passive TCP and dual-stack proofs in first-seen order. The
// caller still owns TTL, owner changes, binding policy and publication.
TRAFFIC_API int traffic_dnsmap(const char *path, size_t offset, unsigned logs,
                               char *extra, unsigned count)
{
    if (!offset || offset > 16u*1024*1024 || !logs || logs > 50000 || count > 16384) return 0;
    int dir = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return 0;
    FILE *input = file_at(dir, "identity.json", false), *out = NULL;
    struct table rows = {0};
    const int capacity = 256 * 400;
    char *buf = malloc(capacity);
    int result = 0;
    if (!input || !buf || fseeko(input, (off_t)offset, SEEK_SET) ||
        !init(&rows, logs + count)) goto end;
    while (logs)
        if (!fgets(buf, capacity, input) || !log_block(&rows, buf, &logs)) goto end;
    if (fgetc(input) != EOF || !finish(&input)) goto end;
    for (unsigned i = 0; i < count; i++) {
        char *row = strsep(&extra, "\n");
        if (!row || !*row || strlen(row) >= MAX_LINE-1 || strchr(row, '\r') ||
            !find(&rows, row, true)) goto end;
    }
    if (!extra || *extra) goto end;
    out = file_at(dir, "dnsmap.native", true);
    if (!out) goto end;
    for (struct entry *p = rows.first; p; p = p->order)
        if (fprintf(out, "%s\n", p->key) < 0) goto end;
    if (!finish(&out) || renameat(dir, "dnsmap.native", dir, "dnsmap.tsv")) goto end;
    result = (int)rows.count;
end:
    finish(&input);
    finish(&out);
    unlinkat(dir, "dnsmap.native", 0);
    close(dir);
    release(&rows);
    free(buf);
    return result;
}

// Match freshly observed TCP tuples once per scan. Empty = missing, "-"
// = multiple distinct lifetimes. A conflict must remain sticky even if the
// final ID occurs again. Output slots follow the caller's pending key order.
TRAFFIC_API int traffic_bind(const char *path, char *keys, unsigned count, char *results, size_t bytes)
{
    if (!count || count > 8192 || bytes != count * 32) return 0;
    int dir = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return 0;
    FILE *flows = file_at(dir, "flow.delta", false);
    close(dir);
    if (!flows) return 0;
    int ok = 0;
    struct table index = {0};
    if (!init(&index, count)) goto end;
    memset(results, 0, bytes);
    for (unsigned i = 0; i < count; i++) {
        char *key = strsep(&keys, "\n");
        if (!key || !*key) goto end;
        struct entry *item = find(&index, key, true);
        if (!item || item->index) goto end;
        item->index = i + 1;
    }
    if (keys) goto end;
    char line[MAX_LINE];
    while (fgets(line, sizeof(line), flows)) {
        if (!complete(line)) goto end;
        char *p = strchr(line, '\t');
        if (!p) goto end;
        *p = 0;
        p = line;
        char *v[8];
        unsigned n = 0;
        while (n < 8 && p) v[n++] = strsep(&p, "|");
        if (n < 7 || p || strcmp(v[1], "tcp") || strcmp(v[6], "z:0")) continue;
        char src[40], dst[40], tuple[112];
        if (strchr(v[2], ':') && (strlen(v[2]) != 39 || strlen(v[4]) != 39)) {
            if (!expand(v[2], src) || !expand(v[4], dst)) continue;
            v[2] = src;
            v[4] = dst;
        }
        int size = snprintf(tuple, sizeof(tuple), "%s|%s|%s|%s", v[2], v[4], v[3], v[5]);
        if (size < 0 || (size_t)size >= sizeof(tuple)) goto end;
        struct entry *item = find(&index, tuple, false);
        if (!item) continue;
        const char *id = n == 8 ? v[7] : "legacy";
        if (!*id || strlen(id) >= 32 || !strcmp(id, "-")) goto end;
        char *slot = results + (item->index - 1) * 32;
        if (!*slot) strcpy(slot, id);
        else if (strcmp(slot, id)) strcpy(slot, "-");
    }
    ok = 1;
end:
    release(&index);
    return finish(&flows) && ok;
}

/* A fully offloaded connection can outlive the bridge's 60s nft
 * observations. Return one stable CT lifetime per candidate, only on
 * a real HW credit in this cut. Never use these bytes as another total. */
TRAFFIC_API int traffic_hw_ids(const char *path, const char *tick, char *keys,
                               unsigned count, char *ids, size_t size)
{
    if (!count || count > 1024 || size != count * 24) return 0;
    int dir = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return 0;
    FILE *f = file_at(dir, "flow.sources", false);
    close(dir);
    if (!f) return 0;
    struct table index = {0};
    int ok = 0;
    if (!init(&index, count)) goto end;
    memset(ids, 0, size);
    for (unsigned i = 0; i < count; ++i) {
        char *ip = strsep(&keys, "\n");
        if (!ip || !*ip) goto end;
        struct entry *item = find(&index, ip, true);
        if (!item || item->index) goto end;
        item->index = i + 1;
    }
    if (keys) goto end;
    char line[MAX_LINE];
    while (fgets(line, sizeof(line), f)) {
        if (!complete(line)) goto end;
        line[strlen(line)-1] = 0;
        char *p = line, *cols[8];
        for (unsigned i = 0; i < 8; ++i)
            if (!(cols[i] = strsep(&p, "\t"))) goto end;
        if (p || strcmp(cols[0], tick)) goto end;
        if (!strcmp(cols[6], "0") && !strcmp(cols[7], "0")) continue;
        p = cols[1];
        char *v[8];
        for (unsigned i = 0; i < 8; ++i)
            if (!(v[i] = strsep(&p, "|"))) goto end;
        if (p || strcmp(v[6], "z:0") || strncmp(v[7], "id:", 3)) continue;
        char *id = v[7] + 3;
        size_t n = strlen(id);
        if (!n || n > 20 || *id == '0' || strspn(id, "0123456789") != n) continue;
        struct entry *a = find(&index, v[2], false), *b = find(&index, v[4], false);
        if (!!a == !!b) continue;
        char *slot = ids + ((a ? a : b)->index - 1) * 24;
        /* Stable across unordered CT dumps. A new oldest connection
         * needs a new positive L2 observation before it can be pinned. */
        if (!*slot || n < strlen(slot) || (n == strlen(slot) && strcmp(id, slot) < 0))
            memcpy(slot, id, n + 1);
    }
    ok = 1;
end:
    release(&index);
    return finish(&f) && ok;
}

static bool pair_key(char key[80], const char *src, const char *dst)
{
    if (strlen(src) > 39 || strlen(dst) > 39 ||
        (strchr(src, ':') && strlen(src) != 39) || (strchr(dst, ':') && strlen(dst) != 39))
        return false;
    int n = snprintf(key, 80, "%s|%s", src, dst);
    return n > 0 && n < 80;
}

// If the active projection is not possible, retain the complete DNS list.
static bool pairs(int dir, struct table *t)
{
    FILE *f = file_at(dir, "flow.delta", false);
    if (!f) return false;
    char line[MAX_LINE], key[80];
    bool ok = false;
    unsigned count = 0;
    while (fgets(line, sizeof(line), f)) {
        if (++count > 2048 || !complete(line)) goto end;
        char *p = line, *v[8];
        unsigned n = 0;
        (void)strsep(&p, "\t");
        p = line;
        while (p && n < 8) v[n++] = strsep(&p, "|");
        if (p || n < 7) goto end;
        if (strcmp(v[6], "z:0")) continue;
        if (!pair_key(key, v[2], v[4]) || !find(t, key, true)) goto end;
    }
    ok = t->first != NULL;
end:
    return finish(&f) && ok;
}

static bool pins(int dir, struct table *hosts)
{
    FILE *f = file_at(dir, "pins.tsv", false);
    if (!f) return errno == ENOENT;
    char line[MAX_LINE];
    unsigned count = 0;
    bool ok = true;
    while (fgets(line, sizeof(line), f)) {
        if (++count > 2049 || !complete(line)) { ok = false; break; }
        if (count == 1) continue;
        char *p = strchr(line, '\t');
        if (!p) continue;
        p++;
        p[strcspn(p, "\t\n")] = 0;
        struct entry *item = find(hosts, p, true);
        if (!item) { ok = false; break; }
        item->wanted = true;
    }
    return finish(&f) && ok;
}

static bool write_hosts(int dir, struct table *hosts, bool reset, unsigned expected)
{
    FILE *f = file_at(dir, "newhosts.native", true);
    if (!f) return false;
    unsigned count = 0;
    for (struct entry *p = hosts->first; p; p = p->order) {
        if (!p->scoped || (!reset && p->known)) continue;
        if (fprintf(f, "%s\n", p->key) < 0) break;
        count++;
    }
    return finish(&f) && count == expected;
}

TRAFFIC_API int traffic_project(const char *path, unsigned rows, int project, unsigned limit,
                                double deadline, char *receipt, size_t capacity)
{
    if (!rows || rows > MAX_HINTS || limit < 50000 || limit > 150000 || !timely(deadline)) return 0;
    int dir = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) return 0;
    struct table hosts = {0}, active_pairs = {0};
    FILE *dns = NULL, *names = NULL, *selected = NULL, *matched = NULL;
    unsigned seen = 0, used = 0, total = 0, missing = 0, cache = 0, labels = 0;
    bool active = false, wanted = false, reset = false;
    int ok = 0;
    char line[MAX_LINE], copy[MAX_LINE], key[80];
    struct stat info;
    if (!init(&hosts, rows)) goto end;
    if (project && rows >= 128 && init(&active_pairs, 2048) && pairs(dir, &active_pairs)) {
        selected = file_at(dir, "active-dns.native", true);
        active = selected != NULL;
    }
    dns = file_at(dir, "dnsmap.tsv", false);
    names = file_at(dir, "namemap.tsv", false);
    if (!dns || !names) goto end;
    while (fgets(line, sizeof(line), dns)) {
        if (++seen > rows || !complete(line) || (!(seen % 256) && !timely(deadline))) goto end;
        strcpy(copy, line);
        char *p = copy, *src = strsep(&p, "\t"), *host = strsep(&p, "\t"), *dst = strsep(&p, "\t");
        if (!host || !dst || !p) goto end;
        struct entry *item = find(&hosts, host, true);
        if (!item) goto end;
        if (!item->scoped && *host && strcmp(host, "-")) {
            item->scoped = true;
            total++;
        }
        if (project && rows < 128) item->wanted = true;
        if (!active) continue;
        if (!pair_key(key, src, dst)) {
            active = false;
        } else if (find(&active_pairs, key, false)) {
            if (++used > 2048 || used * 2 > rows) active = false;
            else {
                if (fputs(line, selected) < 0) goto end;
                item->wanted = true;
            }
        }
    }
    if (!finish(&dns) || !finish(&selected) || seen != rows || !timely(deadline)) goto end;
    if ((active || (project && rows < 128)) && !fstat(fileno(names), &info) &&
        info.st_size >= 32768 && pins(dir, &hosts)) {
        matched = file_at(dir, "active-names.native", true);
        wanted = matched != NULL;
    }
    missing = total;
    while (fgets(line, sizeof(line), names)) {
        if (!complete(line) || (!(cache % 256) && !timely(deadline))) goto end;
        if (++cache > limit) {
            reset = true;
            missing = total;
            break;
        }
        if (!missing && !wanted) continue;
        char *tab = line + strcspn(line, "\t\n");
        char delim = *tab;
        *tab = 0;
        struct entry *item = find(&hosts, line, false);
        *tab = delim;
        if (!item) continue;
        if (item->scoped && !item->known) {
            missing--;
            item->known = true;
        }
        if (wanted && item->wanted) {
            if (++labels > 4096) wanted = false;
            else if (fputs(line, matched) < 0) goto end;
        }
    }
    if (!finish(&names) || !finish(&matched) || !timely(deadline)) goto end;
    if (missing && !write_hosts(dir, &hosts, reset, missing)) goto end;
    bool publish_labels = !missing && wanted && !reset;
    int n = snprintf(receipt, capacity, "%s%snames:%u:%s%u|", active ? "active:" : "",
                     publish_labels ? "labels:" : "", rows, reset ? "reset:" : "", missing);
    if (n < 0 || (size_t)n >= capacity || !timely(deadline)) goto end;
    if (active && renameat(dir, "active-dns.native", dir, "active-dns.tsv")) goto end;
    if (publish_labels && renameat(dir, "active-names.native", dir, "active-names.tsv")) goto end;
    if (missing && renameat(dir, "newhosts.native", dir, "newhosts.txt")) goto end;
    ok = 1;
end:
    finish(&dns);
    finish(&names);
    finish(&selected);
    finish(&matched);
    unlinkat(dir, "active-dns.native", 0);
    unlinkat(dir, "active-names.native", 0);
    unlinkat(dir, "newhosts.native", 0);
    close(dir);
    release(&hosts);
    release(&active_pairs);
    return ok;
}
