// SPDX-License-Identifier: GPL-2.0-only
/* Pure CPU reference for a sealed HNAT window. No file, device or policy
 * access. The caller owns the buffers and decides whether to submit a batch. */
#include <arpa/inet.h>
#include <endian.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define SAFE_MAX ((UINT64_C(1) << 53) - 1)
#define ROW_MAX ((UINT64_C(1) << 48) - 1)

/* Fixed little-endian output. Keys are (family or zero, address, direction).
 * Tuples and expected results use the same layout as dpdk_delta_batch. */
struct batch {
	uint8_t tuples[32][48], keys[32][18], expected[384], slots;
};
_Static_assert(sizeof(struct batch) == 2497, "PPE batch ABI");

static void put64(void *p, uint64_t n)
{
	n = htole64(n);
	memcpy(p, &n, sizeof(n));
}

static void put16(void *p, unsigned n)
{
	uint16_t v = htons(n);
	memcpy(p, &v, sizeof(v));
}

static unsigned port(const uint8_t *p)
{
	return p[0] * 256u + p[1];
}

static bool prefix(const uint8_t *a, const uint8_t *b, unsigned bits)
{
	unsigned len = bits / 8, rem = bits % 8;
	return !memcmp(a, b, len) && (!rem || !((a[len] ^ b[len]) >> (8 - rem)));
}

/* A network can overlap another LAN prefix. Exclude every router address
 * and every IPv4 network/broadcast endpoint, even on a more specific LAN. */
static bool local(const uint8_t *addr, unsigned family, const uint8_t *lan, size_t n)
{
	bool found = false;
	for (size_t i = 0; i < n; i++, lan += 18) {
		if (family != lan[0] || !prefix(addr, lan + 2, lan[1])) continue;
		if (!memcmp(addr, lan + 2, 16)) return false;
		if (family == 4 && lan[1] < 31) {
			uint32_t ip;
			memcpy(&ip, addr, 4);
			uint32_t mask = UINT32_MAX >> lan[1], host = ntohl(ip) & mask;
			if (!host || host == mask) return false;
		}
		found = true;
	}
	if (!found) return false;
	if (family == 4)
		return (addr[0] & 0xf0) != 0xe0 && (addr[0] != 169 || addr[1] != 254) &&
		       memcmp(addr, (const uint8_t[4]){0}, 4);
	return addr[0] != 0xff && (addr[0] != 0xfe || (addr[1] & 0xc0) != 0x80) &&
	       memcmp(addr, (const uint8_t[16]){0}, 16);
}

static char *word(char **p)
{
	char *s;
	while ((s = strsep(p, " \t\r")) && !*s) {}
	return s;
}

static bool number(char **p, uint64_t max, uint64_t *out)
{
	const char *s = word(p);
	uint64_t n = 0;
	if (!s) return false;
	for (; *s; s++) {
		unsigned d = *s - '0';
		if (d > 9 || d > max || n > (max - d) / 10) return false;
		n = n * 10 + d;
	}
	*out = n;
	return true;
}

static unsigned rule(const uint8_t *bank, unsigned count, unsigned family,
                     const uint8_t *dst, unsigned dp, unsigned proto)
{
	for (unsigned i = 0; i < count; i++, bank += 24)
		if (family == bank[0] && (!bank[2] || bank[2] == proto) &&
		    port(bank + 4) <= dp && dp <= port(bank + 6) && prefix(dst, bank + 8, bank[1]))
			return i + 1;
	return 0;
}

static bool valid_prefix(const uint8_t *p)
{
	return (p[0] == 4 && p[1] <= 32) || (p[0] == 6 && p[1] <= 128);
}

/* The input is a private writable copy with a trailing NUL. Reject anything
 * outside the kernel's ASCII grammar before the first hardware operation.
 * Return zero for unsupported syntax so the legacy parser remains authoritative. */
int dpdk_ppe_v1(char *raw, size_t len, const uint8_t *lan, size_t nets,
                const uint8_t *bank, size_t rules, uint8_t *out, size_t capacity)
{
	if (!len || len > 196608 || raw[len-1] != '\n' || memchr(raw, 0, len) ||
	    nets > 32 || rules > 8 || capacity < 64) return 0;
	for (size_t i = 0; i < nets; i++)
		if (!valid_prefix(lan + i*18) || !lan[i*18+1]) return 0;
	for (size_t i = 0; i < rules; i++)
		if (!valid_prefix(bank + i*24)) return 0;

	char *line = strsep(&raw, "\n"), *name = word(&line);
	if (!name) return 0;
	bool bridge = !strcmp(name, "ppe-delta-v2");
	if (!bridge && strcmp(name, "ppe-delta-v1")) return 0;
	uint64_t ms, total, packets, skipped, missed, reads, unassigned, bridged = 0;
	if (!number(&line, 5000, &ms) || !ms || !number(&line, SAFE_MAX, &total) ||
	    !number(&line, SAFE_MAX, &packets) || !number(&line, total, &skipped) ||
	    !number(&line, SAFE_MAX, &missed) || !number(&line, SAFE_MAX, &reads) || !reads ||
	    !number(&line, packets, &unassigned) || word(&line) || missed > reads) return 0;

	uint64_t left = total - skipped, remaining = packets - unassigned, sums[43];
	unsigned rows = 0, slots = 0;
	struct batch *batch = NULL;
	while (raw && *raw) {
		if (rows >= 1024 || rows >= reads - missed) return 0;
		unsigned pos = rows % 32;
		if (!pos) {
			size_t offset = 64 + rows / 32 * sizeof(*batch);
			if (capacity < offset + sizeof(*batch)) return 0;
			batch = (struct batch *)(out + offset);
			memset(batch, 0, sizeof(*batch));
			memset(sums, 0, sizeof(sums));
			slots = 0;
		}
		line = strsep(&raw, "\n");
		char *src = word(&line), *dst = word(&line);
		uint64_t sp, dp, proto, dir, bytes, count;
		if (!src || !dst || !number(&line, 65535, &sp) || !number(&line, 65535, &dp) ||
		    !number(&line, 17, &proto) || (proto != 6 && proto != 17) ||
		    !number(&line, bridge ? 2 : 1, &dir) || !number(&line, ROW_MAX, &bytes) ||
		    bytes > left || !number(&line, remaining, &count) || word(&line)) return 0;
		left -= bytes;
		remaining -= count;
		if (dir == 2) {
			bridged += bytes;
			dir = 0;
		}

		uint8_t a[16] = {0}, b[16] = {0};
		unsigned family = strchr(src, ':') ? 6 : 4;
		int af = family == 6 ? AF_INET6 : AF_INET;
		if (inet_pton(af, src, a) != 1 || inet_pton(af, dst, b) != 1) return 0;
		/* Python versions differ on mapped IPv4 address properties. */
		static const uint8_t mapped[12] = {[10] = 255, [11] = 255};
		if (family == 6 && (!memcmp(a, mapped, 12) || !memcmp(b, mapped, 12))) return 0;
		bool in_a = false, in_b = false;
		for (size_t i = 0; i < nets; i++) {
			const uint8_t *p = lan + i * 18;
			if (family != p[0]) continue;
			in_a |= prefix(a, p + 2, p[1]);
			in_b |= prefix(b, p + 2, p[1]);
		}
		bool known = in_a != in_b && local(in_a ? a : b, family, lan, nets);
		bool swap = known && in_b;
		if (swap) dir ^= 1;
		uint8_t key[18] = {0};
		if (known) {
			key[0] = family;
			memcpy(key + 1, swap ? b : a, 16);
		}
		key[17] = dir;
		unsigned slot = 0;
		while (slot < slots && memcmp(key, batch->keys[slot], 18)) slot++;
		if (slot == slots) memcpy(batch->keys[slots++], key, 18);

		uint8_t *tuple = batch->tuples[pos];
		tuple[0] = family;
		tuple[1] = proto;
		put16(tuple + 2, swap ? dp : sp);
		put16(tuple + 4, swap ? sp : dp);
		memcpy(tuple + 6, swap ? b : a, 16);
		memcpy(tuple + 22, swap ? a : b, 16);
		tuple[38] = slot;
		tuple[39] = dir;
		put64(tuple + 40, bytes);
		unsigned match = rule(bank, rules, family, tuple + 22, swap ? sp : dp, proto);
		sums[slot] += bytes;
		sums[32 + (proto == 17)] += bytes;
		sums[34 + match] += bytes;
		batch->expected[348 + pos] = match;
		rows++;
		if (pos == 31 || !*raw) {
			unsigned best = 0;
			for (unsigned i = 0; i < 43; i++) {
				if (i < 32 && sums[i] > sums[best]) best = i;
				put64(batch->expected + i*8, sums[i]);
			}
			batch->expected[344] = best;
			batch->slots = slots;
		}
	}
	if (left || remaining) return 0;
	const uint64_t header[] = {ms, total, packets, skipped, missed, reads, rows,
	                           bridge ? bridged : UINT64_MAX};
	for (unsigned i = 0; i < 8; i++) put64(out + i*8, header[i]);
	return 1;
}

/* The window ABI is independent of the CX0 mailbox. All integers are
 * little-endian, including the zero-based indices of the five leaders.
 * Keep first-seen order for the private per-IP report. */
struct client {
	char addr[40]; /* binary family/address during accumulation, then text */
	uint8_t bytes[2][8];
};
struct summary {
	uint8_t totals[11][8], unknown[8], count[8], top[5][8];
	struct client clients[];
};
_Static_assert(sizeof(struct summary) == 144 && sizeof(struct client) == 56,
               "PPE window ABI");

static uint64_t get64(const void *p)
{
	uint64_t n;
	memcpy(&n, p, sizeof(n));
	return le64toh(n);
}

static uint64_t volume(const struct client *c)
{
	return get64(c->bytes[0]) + get64(c->bytes[1]);
}

/* Consume only CPU references, before any submission. Python credits CX0
 * separately when the entire reply matches that same reference. */
int dpdk_ppe_reduce_v1(const uint8_t *data, size_t len, size_t rows, uint64_t total,
                       uint8_t *out, size_t capacity)
{
	if (!data || !out || !rows || rows > 1024 || total > SAFE_MAX ||
	    len != ((rows + 31) / 32) * sizeof(struct batch) ||
	    capacity < sizeof(struct summary) + rows * sizeof(struct client)) return 0;
	struct summary *s = (struct summary *)out;
	memset(s, 0, sizeof(*s));
	uint16_t index[2048] = {0}; /* one-based, at most half full */
	unsigned count = 0;
	uint64_t left = total, protocols = total, rules = total;
	for (size_t start = 0; start < rows; start += 32, data += sizeof(struct batch)) {
		const struct batch *b = (const struct batch *)data;
		if (!b->slots || b->slots > 32 || b->slots > rows - start) return 0;
		for (unsigned j = 0; j < b->slots; j++) {
			const uint8_t *key = b->keys[j];
			uint64_t n = get64(b->expected + j * 8);
			if (n > left || key[17] > 1) return 0;
			left -= n;
			if (!key[0]) {
				put64(s->unknown, get64(s->unknown) + n);
				continue;
			}
			if ((key[0] != 4 && key[0] != 6) ||
			    (key[0] == 4 && memcmp(key + 5, (const uint8_t[12]){0}, 12))) return 0;
			uint32_t hash = 2166136261u;
			for (unsigned k = 0; k < 17; k++)
				hash = (hash ^ key[k]) * 16777619u;
			unsigned pos = hash & 2047;
			while (index[pos] && memcmp(s->clients[index[pos]-1].addr, key, 17))
				pos = (pos + 1) & 2047;
			if (!index[pos]) {
				struct client *c = &s->clients[count];
				memset(c, 0, sizeof(*c));
				memcpy(c->addr, key, 17);
				index[pos] = ++count;
			}
			uint8_t *dest = s->clients[index[pos]-1].bytes[key[17]];
			put64(dest, get64(dest) + n);
		}
		for (unsigned j = 0; j < 11; j++) {
			uint64_t n = get64(b->expected + (32 + j) * 8);
			uint64_t *remaining = j < 2 ? &protocols : &rules;
			if (n > *remaining) return 0;
			*remaining -= n;
			put64(s->totals[j], get64(s->totals[j]) + n);
		}
	}
	if (left || protocols || rules) return 0;
	put64(s->count, count);
	uint64_t known = total - get64(s->unknown);
	for (unsigned i = 0; i < count; i++) {
		struct client *c = &s->clients[i];
		uint8_t key[17];
		memcpy(key, c->addr, sizeof(key));
		memset(c->addr, 0, sizeof(c->addr));
		int af = key[0] == 4 ? AF_INET : AF_INET6;
		/* Some libc implementations print compatible IPv6 addresses
		 * in dotted notation. Defer these to Python for exact tie order. */
		if (!inet_ntop(af, key + 1, c->addr, sizeof(c->addr)) ||
		    (af == AF_INET6 && strchr(c->addr, '.'))) return 0;
		uint64_t bytes = volume(c);
		if (bytes > known) return 0;
		known -= bytes;
		unsigned j = i < 5 ? i : 5;
		while (j) {
			const struct client *prev = &s->clients[get64(s->top[j-1])];
			if (bytes < volume(prev) ||
			    (bytes == volume(prev) && strcmp(c->addr, prev->addr) >= 0)) break;
			if (j < 5) memcpy(s->top[j], s->top[j-1], 8);
			j--;
		}
		if (j < 5) put64(s->top[j], i);
	}
	return known == 0;
}

/* Only the private clients object. The monitor owns the enclosing JSON,
 * session checks, size limit and atomic publication. */
size_t dpdk_ppe_clients_v1(const uint8_t *data, size_t len, char *out, size_t capacity)
{
	if (!data || !out || len < sizeof(struct summary) || capacity < 3) return 0;
	const struct summary *s = (const struct summary *)data;
	uint64_t count = get64(s->count);
	if (count > 1024 || len < sizeof(*s) + count * sizeof(struct client)) return 0;
	out[0] = '{';
	size_t used = 1;
	for (unsigned i = 0; i < count; i++) {
		const struct client *c = &s->clients[i];
		if (!c->addr[0] || !memchr(c->addr, 0, sizeof(c->addr)) ||
		    c->addr[strspn(c->addr, "0123456789abcdefABCDEF:.")]) return 0;
		int n = snprintf(out + used, capacity - used, "%s\"%s\":[%" PRIu64 ",%" PRIu64 "]",
		                 i ? "," : "", c->addr, get64(c->bytes[0]), get64(c->bytes[1]));
		if (n < 0 || (size_t)n >= capacity - used) return 0;
		used += n;
	}
	if (capacity - used < 2) return 0;
	out[used++] = '}';
	out[used] = 0;
	return used;
}
