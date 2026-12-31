// SPDX-License-Identifier: Apache-2.0
// Fast path for the schema-2 MT798x lifetime ABI. Unsupported formats,
// ambiguous identities and torn snapshots are retried by connections.awk.
// No input, cursor or committed ledger is ever modified by this process.
#define _GNU_SOURCE
#include "observe.h"
#include <limits.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

typedef unsigned long long U;
#define REQUIRE(x) do { if (!(x)) exit(2); } while (0)
#define SAFE (1ULL<<53)
#define SLOTS 65536
#define KEY 256
static inline bool EQ(const char *a, const char *b)
{
    return *a == *b && strcmp(a, b) == 0;
}

struct counts { U bytes[2], packets[2], sw[2], hw[2]; };
struct billing_delta { const char *key; U bytes[2], sw[2], hw[2]; };
struct flow {
    struct flow *next;
    U id, when, activity, closed;
    char *key, *terminal;
    struct billing_delta *bill;
    char generic[4];
    bool live, active, tagged;
    struct counts prev;
};
static struct flow *slots[SLOTS];
static U occupied[SLOTS / 64];
static unsigned entries, restored, observed, live, active, saved, new_seen, merged;
static unsigned tagged, capacity;
static U at, mono, prev_mono, elapsed, floor_id, high, max_id, cursor, seq, gaps;
static U clients, router, unknown[2], sw[2], hw[2], other[2], total;
static bool prev_clean, have_high, missing6, window_ok, configured6, have_cursor;
static unsigned metadata;
struct address_set {
    const char *text;
    const char **keys;
    size_t mask;
};
static struct address_set local, excluded[2];
static bool veto_all[2];
static struct network { unsigned char addr[16]; int bits, v6; } nets[256];
static int networks;

static U number(const char *s)
{
    // All CT and state fields use canonical unsigned decimal. Preserve
    // the full lifetime range without strtoull's locale and errno path.
    REQUIRE(*s && (*s != '0' || !s[1]));
    U n = 0;
    do {
        unsigned digit = (unsigned char)*s++ - '0';
        REQUIRE(digit <= 9 && (n < ULLONG_MAX / 10 ||
                (n == ULLONG_MAX / 10 && digit <= ULLONG_MAX % 10)));
        n = n * 10 + digit;
    } while (*s);
    return n;
}

// One process owns one scan. Pack permanent keys into scan-lifetime
// blocks. The terminal cursor may contain an unusually long legacy key.
static char *copy(const char *s)
{
    static char *next;
    static size_t left;
    size_t n = strlen(s) + 1;
    if (n > left) {
        left = n > 8192 ? n : 8192;
        next = malloc(left);
        REQUIRE(next);
    }
    char *v = next;
    memcpy(v, s, n);
    left -= n;
    next += n;
    return v;
}

static FILE *open_file(const char *path, const char *mode)
{
    FILE *f = fopen(path, mode);
    REQUIRE(f);
    return f;
}

static void finish(FILE *f)
{
    REQUIRE(!ferror(f) && !fclose(f));
}

static int fields(char *s, char delim, char **v, int size)
{
    int n = 0;
    do {
        REQUIRE(n < size);
        v[n++] = s;
        s = strchr(s, delim);
        if (s) *s++ = 0;
    } while (s);
    return n;
}

static struct flow *find_flow(U id)
{
    static struct flow *block;
    REQUIRE(id);
    unsigned bucket = (id ^ (id >> 32)) & (SLOTS-1);
    for (struct flow *f = slots[bucket]; f; f = f->next)
        if (f->id == id) return f;
    REQUIRE(entries < 2*SLOTS+8192);
    if (!(entries % 64)) {
        block = calloc(64, sizeof(*block));
        REQUIRE(block);
    }
    struct flow *f = &block[entries++ % 64];
    f->id = id;
    f->next = slots[bucket];
    slots[bucket] = f;
    occupied[bucket / 64] |= 1ULL << (bucket % 64);
    return f;
}

// Preserve the original bucket and chain order, including ties in the
// classifier. Skip empty runs when publishing a small or idle table.
static unsigned next_bucket(unsigned start)
{
    if (start >= SLOTS) return SLOTS;
    unsigned word = start / 64;
    U bits = occupied[word] & (~0ULL << (start % 64));
    while (!bits) {
        if (++word == SLOTS / 64) return SLOTS;
        bits = occupied[word];
    }
    return word * 64 + __builtin_ctzll(bits);
}

// Missing, idle and unowned flows need no billing storage. A live row
// and a terminal row for the same lifetime share this one accumulator.
static struct billing_delta *new_bill(void)
{
    static struct billing_delta *block;
    static unsigned used;
    if (!(used % 64)) {
        block = calloc(64, sizeof(*block));
        REQUIRE(block);
    }
    return &block[used++ % 64];
}

// Long conflict lists can contain 256 neighbours. Index them once per
// scan. Small or empty lists retain the allocation-free spelling check.
static void index_addresses(struct address_set *set, char *list)
{
    REQUIRE(!strpbrk(list, "\t\n"));
    set->text = list;
    if (strlen(list) < 128) return;
    size_t count = 0, slots_needed = 1;
    for (const char *p = list; *p; p++)
        if (*p != ' ' && (p == list || p[-1] == ' ')) count++;
    while (slots_needed < count * 2) slots_needed *= 2;
    set->keys = calloc(slots_needed, sizeof(*set->keys));
    REQUIRE(set->keys);
    set->mask = slots_needed - 1;
    char *ip;
    while ((ip = strsep(&list, " "))) {
        if (!*ip) continue;
        size_t i = hash_key(ip) & set->mask;
        while (set->keys[i] && !EQ(set->keys[i], ip)) i = (i + 1) & set->mask;
        set->keys[i] = ip;
    }
}

static bool listed(const struct address_set *index, const char *ip)
{
    if (index->keys) {
        size_t i = hash_key(ip) & index->mask;
        while (index->keys[i]) {
            if (EQ(index->keys[i], ip)) return true;
            i = (i + 1) & index->mask;
        }
        return false;
    }
    const char *set = index->text;
    if (!*set || !*ip) return false;
    size_t n = strlen(ip);
    for (const char *p = set; (p = strstr(p, ip)); p += n)
        if ((p == set || p[-1] == ' ') && (!p[n] || p[n] == ' ')) return true;
    return false;
}

static void prefixes(char *list, int v6)
{
    char *token;
    while ((token = strsep(&list, " ,\t"))) {
        if (!*token) continue;
        REQUIRE(networks < 256);
        struct network *net = &nets[networks++];
        char *bits = strchr(token, '/');
        REQUIRE(bits);
        *bits++ = 0;
        U width = number(bits);
        REQUIRE(width && width <= (v6 ? 128 : 32));
        net->bits = width;
        net->v6 = v6;
        REQUIRE(inet_pton(v6 ? AF_INET6 : AF_INET, token, net->addr) == 1);
    }
}

static bool lan(const unsigned char *addr, bool v6)
{
    for (int i = 0; i < networks; i++) {
        struct network *net = &nets[i];
        int n = net->bits/8, rem = net->bits%8;
        if (net->v6 == v6 && !memcmp(net->addr, addr, n) &&
            (!rem || !((net->addr[n] ^ addr[n]) >> (8-rem)))) return true;
    }
    return false;
}

static void address(char *dest, unsigned char *raw, const char *src, bool v6)
{
    REQUIRE(inet_pton(v6 ? AF_INET6 : AF_INET, src, raw) == 1);
    if (!v6) {
        REQUIRE(strlen(src) <= 15);
        strcpy(dest, src);
        return;
    }
    REQUIRE(!strchr(src, '.') && !strpbrk(src, "ABCDEF"));
    // The live and terminal views must use identical expanded lowercase
    // keys even when one of them prints a compressed address.
    REQUIRE(expand_address(dest, raw, AF_INET6));
}

static void restore(char *line)
{
    if (!strncmp(line, "@closed\t", 8)) {
        char *p = line + 8;
        REQUIRE(!have_cursor);
        have_cursor = true;
        cursor = number(strsep(&p, "\t"));
        unsigned n = 0;
        while (p) {
            char *row = strsep(&p, "\t"), *v[9], *key = strchr(row, '|');
            REQUIRE(++n <= 4096 && key);
            char *terminal = copy(key + 1);
            REQUIRE(fields(row, '|', v, 9) == 9);
            U stamp = number(v[0]);
            REQUIRE(stamp && stamp <= cursor && cursor-stamp < 4096 && number(v[3]) <= 255);
            struct flow *f = find_flow(number(v[1]));
            REQUIRE(!f->terminal && !f->key);
            f->closed = stamp;
            f->terminal = terminal;
        }
        return;
    }
    char *v[11];
    int n = fields(line, '\t', v, 11);
    if (*v[0] == '@') {
        REQUIRE(n == 2);
        U val = number(v[1]);
        unsigned flag;
        if (EQ(v[0], "@sample")) { prev_mono = val; flag = 1; }
        else if (EQ(v[0], "@clean")) { REQUIRE(val < 2); prev_clean = val; flag = 2; }
        else if (EQ(v[0], "@sources")) { high = max_id = val; have_high = true; flag = 32; }
        else if (EQ(v[0], "@floor")) { floor_id = val; flag = 4; }
        else if (EQ(v[0], "@gaps")) { gaps = val; flag = 8; }
        else { REQUIRE(EQ(v[0], "@schema") && val == 2); flag = 16; }
        REQUIRE(!(metadata & flag));
        metadata |= flag;
        return;
    }
    REQUIRE(++restored <= SLOTS && n >= 8 && EQ(v[7], "total:total") && strlen(v[0]) < KEY);
    char *p = strstr(v[0], "|id:");
    REQUIRE(p);
    struct flow *f = find_flow(number(p + 4));
    REQUIRE(!f->key && !f->terminal);
    if (strstr(v[0], "|z:0|")) REQUIRE(n >= 10 && EQ(v[9], "z0"));
    if (n == 11) {
        REQUIRE(strstr(v[0], "|unknown|") && !strncmp(v[10],"p:",2) && number(v[10]+2) <= 255);
        strcpy(f->generic, v[10]+2);
    } else REQUIRE(!strstr(v[0], "|unknown|"));
    f->key = copy(v[0]);
    for (int i = 0; i < 2; i++) {
        f->prev.bytes[i] = number(v[1+i]);
        f->prev.packets[i] = number(v[3+i]);
    }
    f->when = number(v[5]);
    f->activity = number(v[6]);
    if (n > 8 && *v[8]) {
        char *tags[4];
        REQUIRE(fields(v[8], ':', tags, 4) == 4);
        for (int i = 0; i < 2; i++) {
            f->prev.sw[i] = number(tags[i]);
            f->prev.hw[i] = number(tags[2+i]);
            REQUIRE(f->prev.sw[i] <= f->prev.bytes[i] &&
                    f->prev.hw[i] <= f->prev.bytes[i] - f->prev.sw[i]);
        }
        f->tagged = true;
    }
}

struct record {
    char ip[4][40];
    unsigned char addr[4][16];
    bool v6, tagged;
    const char *port[4], *family, *proto, *num;
    U id, zone, stamp;
    struct counts c;
};

static void parse(char *line, struct record *r, bool closed)
{
    char *p = NULL, *s = strtok_r(line, " \t", &p);
    REQUIRE(s && (EQ(s, "ipv4") || EQ(s, "ipv6")));
    bool v6 = r->v6 = EQ(s, "ipv6");
    r->family = s;
    s = strtok_r(NULL, " \t", &p);
    REQUIRE(s && EQ(s, v6 ? "10" : "2"));
    r->proto = strtok_r(NULL, " \t", &p);
    r->num = strtok_r(NULL, " \t", &p);
    REQUIRE(r->num && number(r->num) <= 255);
    if (closed) {
        char *timeout = strtok_r(NULL, " \t", &p);
        char *state = strtok_r(NULL, " \t", &p);
        REQUIRE(timeout && EQ(timeout,"0") && state && EQ(state,"CLOSED"));
    }
    for (int i = 0; i < 4; i++) r->port[i] = "";
    unsigned ips[2] = {0}, ports[2] = {0}, nb=0, np=0, bytes=0, packets=0, flags=0;
    while ((s = strtok_r(NULL, " \t", &p))) {
        char *value = strchr(s, '=');
        if (!value) {
            REQUIRE(!EQ(s,"ct_src") && !EQ(s,"sw_orig") && !EQ(s,"sw_reply") &&
                    !EQ(s,"ppe_orig") && !EQ(s,"ppe_reply") && !EQ(s,"packets") && !EQ(s,"bytes") &&
                    !EQ(s,"traffic_id") && !EQ(s,"zone") && !EQ(s,"zone-orig") &&
                    !EQ(s,"closed_seq") && !EQ(s,"bytes_total") && !EQ(s,"packets_total"));
            continue;
        }
        *value++ = 0;
        if (EQ(s,"src") || EQ(s,"dst")) {
            unsigned d = *s == 'd';
            REQUIRE(ips[d] < 2);
            unsigned index = 2*ips[d]++ + d;
            address(r->ip[index], r->addr[index], value, v6);
        } else if (EQ(s,"sport") || EQ(s,"dport")) {
            unsigned d = *s == 'd';
            REQUIRE(ports[d] < 2 && number(value) <= 65535);
            r->port[2*ports[d]++ + d] = value;
        } else if (EQ(s,"bytes_total")) {
            REQUIRE(nb < 2);
            r->c.bytes[nb++] = number(value);
        } else if (EQ(s,"packets_total")) {
            REQUIRE(np < 2);
            r->c.packets[np++] = number(value);
        } else if (EQ(s,"bytes")) {
            number(value); bytes++;
        } else if (EQ(s,"packets")) {
            number(value); packets++;
        } else {
            unsigned bit;
            if (EQ(s,"traffic_id")) { bit=1; r->id=number(value); }
            else if (EQ(s,"zone") || EQ(s,"zone-orig")) { bit=2; r->zone=number(value); }
            else if (EQ(s,"closed_seq")) { bit=4; r->stamp=number(value); }
            else if (EQ(s,"ct_src")) { bit=8; REQUIRE(EQ(value,"1")); }
            else if (EQ(s,"sw_orig")) { bit=16; r->c.sw[0]=number(value); }
            else if (EQ(s,"sw_reply")) { bit=32; r->c.sw[1]=number(value); }
            else if (EQ(s,"ppe_orig")) { bit=64; r->c.hw[0]=number(value); }
            else if (EQ(s,"ppe_reply")) { bit=128; r->c.hw[1]=number(value); }
            else continue;
            REQUIRE(!(flags & bit));
            flags |= bit;
        }
    }
    // Both vendor views export the reply tuple, including unconfirmed
    // connections. A partial tuple cannot prove the DNAT endpoint.
    REQUIRE(ips[0] == 2 && ips[1] == 2 && r->id && r->zone <= 65535 && nb == 2 && np == 2);
    unsigned expected_ports = (EQ(r->num,"6") || EQ(r->num,"17")) ? 2 : 0;
    REQUIRE(ports[0] == expected_ports && ports[1] == expected_ports);
    REQUIRE(!(flags & 4) || (r->stamp && (flags & 2)));
    REQUIRE(bytes <= 2 && packets <= 2 && (!(flags & 248) || (flags & 248) == 248));
    r->tagged = (flags & 8) != 0;
    if (v6 && !configured6) missing6 = true;
}

static void make_key(char *buf, const struct record *r, int src, int dst)
{
    int n = snprintf(buf, KEY, "%s|%s|%s|%s|%s|%s|z:%llu|id:%llu", r->family,
                     r->proto, r->ip[src], r->port[src], r->ip[dst], r->port[dst],
                     r->zone, r->id);
    REQUIRE(n > 0 && n < KEY);
}

static void credit(struct record *r, struct flow *f, struct counts *d)
{
    struct counts *p = &f->prev, *c = &r->c;
    bool prior = f->key ? f->tagged && (f->when == prev_mono || f->live)
                        : have_high && r->id > high;
    REQUIRE(r->tagged || !f->tagged);
    if (r->tagged) tagged++;
    for (int i = 0; i < 2; i++) {
        REQUIRE(c->bytes[i] >= p->bytes[i]);
        d->bytes[i] = c->bytes[i] - p->bytes[i];
        REQUIRE(d->bytes[i] < SAFE - total);
        total += d->bytes[i];
        REQUIRE(c->sw[i] <= c->bytes[i] && c->hw[i] <= c->bytes[i] - c->sw[i]);
        if (r->tagged && window_ok && prior) {
            REQUIRE(c->sw[i] >= p->sw[i] && c->hw[i] >= p->hw[i]);
            d->sw[i] = c->sw[i] - p->sw[i];
            d->hw[i] = c->hw[i] - p->hw[i];
            REQUIRE(d->sw[i] <= d->bytes[i] && d->hw[i] <= d->bytes[i] - d->sw[i]);
        }
        sw[i] += d->sw[i];
        hw[i] += d->hw[i];
        other[i] += d->bytes[i] - d->sw[i] - d->hw[i];
    }
    if (r->id > max_id) max_id = r->id;
}

// Keep the lifetime key unchanged when DNAT changes the billed endpoint.
static void attribute(struct record *r, struct flow *f, struct counts *d)
{
    // parse() validated both tuples in the same family. Any veto already
    // excludes the whole flow, so check it once before prefix matching.
    const struct address_set *deny = &excluded[r->v6];
    if (veto_all[r->v6] || ((deny->keys || *deny->text) &&
        (listed(deny, r->ip[0]) || listed(deny, r->ip[1]) ||
         listed(deny, r->ip[2]) || listed(deny, r->ip[3])))) {
        for (int i = 0; i < 2; i++) unknown[i] += d->bytes[i];
        return;
    }
    int src = 0, dst = 1;
    bool from = lan(r->addr[0], r->v6), to = lan(r->addr[1], r->v6);
    if (!from && !to) {
        if (lan(r->addr[2], r->v6) && !listed(&local, r->ip[2])) {
            dst = 2;
            to = true;
        } else if (lan(r->addr[3], r->v6) && !listed(&local, r->ip[3])) {
            src = 3;
            from = true;
        }
    }
    bool client = (from && !listed(&local, r->ip[src])) ||
                  (to && !listed(&local, r->ip[dst]));
    if (!client && !listed(&local, r->ip[0])) {
        for (int i = 0; i < 2; i++) unknown[i] += d->bytes[i];
        return;
    }
    if (client) clients += d->bytes[0] + d->bytes[1];
    else router += d->bytes[0] + d->bytes[1];
    // account() has already verified the immutable lifetime key. Only
    // a translated endpoint needs a second key for billing.
    char translated[KEY];
    const char *key = f->key;
    if (src != 0 || dst != 1) {
        make_key(translated, r, src, dst);
        key = translated;
    }
    if (f->bill) REQUIRE(EQ(key, f->bill->key));
    else {
        f->bill = new_bill();
        f->bill->key = key == f->key ? f->key : copy(key);
    }
    for (int i = 0; i < 2; i++) {
        f->bill->bytes[i] += d->bytes[i];
        f->bill->sw[i] += d->sw[i];
        f->bill->hw[i] += d->hw[i];
    }
}

static void account(char *line, U stamp)
{
    struct record row = {0}, *r = &row;
    struct counts d = {0};
    char key[KEY];
    parse(line, r, stamp != 0);
    REQUIRE(r->stamp == stamp);
    struct flow *f = find_flow(r->id);
    REQUIRE(!f->terminal && (!f->live || stamp));
    if (!f->live) REQUIRE(++observed <= SLOTS);
    if (EQ(r->num,"6") || EQ(r->num,"17")) {
        REQUIRE(EQ(r->proto, EQ(r->num,"6") ? "tcp" : "udp"));
        REQUIRE(*r->port[0] && *r->port[1]);
    } else if (EQ(r->num,"1") || EQ(r->num,"58")) {
        // The closed view omits ICMP names. Resolve only an exact lifetime.
        const char *named = EQ(r->num,"1") ? "icmp" : "icmpv6";
        REQUIRE(!*r->port[0] && !*r->port[1]);
        if (stamp && EQ(r->proto,"unknown")) {
            if (f->key) r->proto = named;
        } else REQUIRE(EQ(r->proto,named));
    } else {
        // Keep field 11 for portless, unnamed protocols. Leave lossy
        // named mappings (GRE, SCTP, ESP etc.) to the migration reader.
        REQUIRE(EQ(r->proto,"unknown") && !*r->port[0] && !*r->port[1]);
        U proto = number(r->num);
        REQUIRE(proto != 47 && proto != 33 && proto != 132 && proto != 136);
        if (f->key) REQUIRE(EQ(f->generic,r->num));
        if (!stamp) strcpy(f->generic,r->num);
    }
    make_key(key, r, 0, 1);
    if (f->key) REQUIRE(EQ(key, f->key) && f->when <= mono);
    else {
        REQUIRE(r->id > floor_id);
        new_seen++;
    }
    credit(r, f, &d);
    if (!f->key) f->key = copy(key);
    U dt = f->when ? mono - f->when : elapsed;
    bool changed = d.bytes[0] || d.bytes[1];
    if (changed) {
        f->activity = at;
        attribute(r, f, &d);
    }
    f->prev = r->c;
    f->tagged = r->tagged;
    f->when = mono;
    if (stamp) {
        int n = snprintf(key, KEY, "%llu|%s|%s|%s|%s|%llu|%s|%s", r->id, r->family,
                         r->num, r->ip[0], r->ip[1], r->zone, r->port[0], r->port[1]);
        REQUIRE(n > 0 && n < KEY);
        f->closed = stamp;
        f->terminal = copy(key);
        merged++;
        if (f->live) {
            live--;
            if (f->active) active--;
        }
    } else {
        live++;
        f->live = true;
        f->active = changed && dt && dt <= 60000;
        if (f->active) active++;
    }
}

static void save(struct flow *f, FILE *state, FILE *delta, FILE *sources)
{
    if (f->bill) {
        const struct billing_delta *d = f->bill;
        fprintf(delta, "%s\t%llu\t%llu\n", d->key, d->bytes[0], d->bytes[1]);
        if (tagged)
            fprintf(sources, "%llu\t%s\t%llu\t%llu\t%llu\t%llu\t%llu\t%llu\n",
                    mono, d->key, d->bytes[0], d->bytes[1],
                    d->sw[0], d->sw[1], d->hw[0], d->hw[1]);
    }
    if (f->closed) return;
    REQUIRE(f->when <= mono);
    if (!f->live && (!f->when || mono-f->when >= 60000)) {
        if (f->id > floor_id) floor_id = f->id;
        return;
    }
    REQUIRE(++saved <= SLOTS);
    struct counts *c = &f->prev;
    fprintf(state, "%s\t%llu\t%llu\t%llu\t%llu\t%llu\t%llu\ttotal:total",
            f->key, c->bytes[0], c->bytes[1], c->packets[0], c->packets[1], f->when, f->activity);
    bool zero = strstr(f->key, "|z:0|") != NULL;
    if (zero || f->tagged || *f->generic) fputc('\t', state);
    if (f->tagged)
        fprintf(state, "%llu:%llu:%llu:%llu", c->sw[0], c->sw[1], c->hw[0], c->hw[1]);
    if (zero) fputs("\tz0", state);
    else if (*f->generic) fputc('\t', state);
    if (*f->generic) fprintf(state, "\tp:%s", f->generic);
    fputc('\n', state);
}

static void publish(bool capture)
{
    // Buffer only the three bulk staging files. Keep the live scan and
    // the short read of the terminal ring on their existing schedules.
    static char buffers[3][8192];
    FILE *state = open_file("native.state","w"), *delta = open_file("native.delta","w");
    FILE *sources = open_file("native.sources","w"), *status = open_file("native.json","w");
    setvbuf(state, buffers[0], _IOFBF, sizeof(buffers[0]));
    setvbuf(delta, buffers[1], _IOFBF, sizeof(buffers[1]));
    setvbuf(sources, buffers[2], _IOFBF, sizeof(buffers[2]));
    fprintf(state, "@schema\t2\n@sample\t%llu\n@closed\t%llu", mono, seq);
    for (unsigned i = next_bucket(0); i < SLOTS; i = next_bucket(i + 1))
        for (struct flow *f = slots[i]; f; f = f->next) {
            if (!f->closed) continue;
            if (seq - f->closed < capacity)
                fprintf(state, "\t%llu|%s", f->closed, f->terminal);
            else if (f->id > floor_id) floor_id = f->id;
        }
    fprintf(state, "\n@gaps\t%llu\n", gaps);
    if (tagged) fprintf(state, "@sources\t%llu\n", max_id);
    for (unsigned i = next_bucket(0); i < SLOTS; i = next_bucket(i + 1))
        for (struct flow *f = slots[i]; f; f = f->next)
            save(f, state, delta, sources);
    fprintf(state, "@clean\t1\n@floor\t%llu\n", floor_id);
    finish(state);
    finish(delta);
    finish(sources);
    char rate[32] = "null";
    if (window_ok) snprintf(rate, sizeof(rate), "%.3f", new_seen * 1000.0 / elapsed);
    U missing = unknown[0] + unknown[1];
    const char *coverage = !tagged ? "unavailable" :
        (!window_ok || other[0] || other[1] ? "partial" : "observed");
    fprintf(status,
        "{\"attribution\":{\"observed_bytes\":%llu,\"client_bytes\":%llu,\"router_bytes\":%llu,"
        "\"unknown_bytes\":%llu,\"unknown_orig\":%llu,\"unknown_reply\":%llu,\"coverage\":\"%s\"},"
        "\"ct_sources\":{\"schema\":1,\"coverage\":\"%s\",\"rejected\":0,"
        "\"orig\":{\"software\":%llu,\"ppe_written\":%llu,\"unknown\":%llu},"
        "\"reply\":{\"software\":%llu,\"ppe_written\":%llu,\"unknown\":%llu}},"
        "\"available\":true,\"sampled_at\":%llu,\"sample_mono_ms\":%llu,\"interval_ms\":%llu,"
        "\"source\":\"conntrack\",\"lan6_missing\":%s,\"counter_coverage\":\"%s\","
        "\"closed_coverage\":\"complete\",\"closed_gap_events\":0,\"closed_lost\":0,"
        "\"closed_merged\":%u,\"invalid_rows\":0,\"counter_resets\":0,\"unknown_baselines\":0,"
        "\"active_connections\":%u,\"transferring_connections\":%u,\"packet_lifetime_rows\":%u,"
        "\"new_connections_per_second\":%s}\n",
        total, clients, router, missing, unknown[0], unknown[1], missing ? "partial" : "classified",
        coverage, sw[0], hw[0], other[0], sw[1], hw[1], other[1], at, mono, elapsed,
        missing6 ? "true" : "false", observed ? "lifetime" : "empty", merged, live, active, live, rate);
    finish(status);
    // Hand off only staged outputs. The collector alone commits flow.state.
    // Preserve the no-delta case for the identity helper and its NPU guard.
    if (!capture) {
        bool billed = clients || router;
        REQUIRE(!(billed ? rename("native.delta","flow.delta") : unlink("native.delta")));
        REQUIRE(!(billed && tagged ? rename("native.sources","flow.sources") : unlink("native.sources")));
        REQUIRE(!rename("native.json","conntrack.json.new"));
        REQUIRE(!rename("native.state","flow.new"));
    }
    printf("%u:%s\n", saved + 6 + !!tagged, window_ok ? rate : "");
    REQUIRE(!fflush(stdout));
}

// The packed @closed row may contain 4096 lifetimes. Bound the read
// itself so a corrupt newline cannot cause an unbounded getline allocation.
static char line[1024 * 1024];

static bool read_line(FILE *file, FILE *snapshot, int limit)
{
    static size_t copied;
    if (!fgets(line, limit, file)) {
        REQUIRE(feof(file) && !ferror(file));
        return false;
    }
    size_t n = strlen(line);
    REQUIRE(n > 1 && line[n-1] == '\n');
    if (snapshot) {
        copied += n;
        REQUIRE(copied <= 8*1024*1024 && fwrite(line,1,n,snapshot) == n);
    }
    line[n-1] = 0;
    return true;
}

static void header(char *line)
{
    char *v[7];
    REQUIRE(fields(line,' ',v,7) == 7 && EQ(v[0],"schema=1") &&
            !strncmp(v[1],"sequence=",9) && !strncmp(v[2],"capacity=",9) &&
            EQ(v[3],"scope=init_net") && EQ(v[4],"unit=ct_lifetime") &&
            !strncmp(v[5],"gaps=",5) && EQ(v[6],"order=desc"));
    seq = number(v[1]+9);
    U bound = number(v[2]+9);
    REQUIRE(bound && bound <= 4096 && seq < SAFE && seq >= cursor && seq-cursor <= bound);
    capacity = bound;
    REQUIRE(gaps == number(v[5]+5) && gaps < SAFE);
}

int main(int argc, char **argv)
{
    REQUIRE(argc == 14);
    umask(0077);
    at = number(argv[4]);
    mono = number(argv[5]);
    U poll = number(argv[6]);
    REQUIRE(at && mono && poll && poll <= 3600);
    configured6 = *argv[9] != 0;
    prefixes(argv[8],0);
    prefixes(argv[9],1);
    for (int i = 0; i < 2; i++) {
        veto_all[i] = EQ(argv[10+i], "all");
        index_addresses(&excluded[i], argv[10+i]);
    }
    index_addresses(&local, argv[12]);
    bool capture = EQ(argv[13],"compare");
    REQUIRE(capture || EQ(argv[13],"run"));
    REQUIRE(!chdir(argv[1]));
    FILE *file = open_file("flow.state","r");
    while (read_line(file,NULL,sizeof(line))) restore(line);
    finish(file);
    REQUIRE((metadata & 31) == 31 && have_cursor && prev_mono && mono > prev_mono);
    elapsed = mono-prev_mono;
    window_ok = EQ(argv[7],"1") && prev_clean && elapsed <= (2*poll+5)*1000;

    file = open_file(argv[2],"r");
    FILE *snapshot = capture ? open_file("native.live","w") : NULL;
    while (read_line(file,snapshot,8192)) account(line,0);
    finish(file);
    if (snapshot) finish(snapshot);

    // Open the terminal ring after the live scan, exactly as the AWK reader does.
    file = open_file(argv[3],"r");
    snapshot = capture ? open_file("native.recent","w") : NULL;
    REQUIRE(read_line(file,snapshot,8192));
    header(line);
    for (U stamp = seq; stamp > cursor; stamp--) {
        REQUIRE(read_line(file,snapshot,8192));
        account(line,stamp);
    }
    finish(file);
    if (snapshot) finish(snapshot);
    publish(capture);
    return 0;
}
