// SPDX-License-Identifier: GPL-2.0-only
/* Shared by the short-lived rpcd readers. No background caches or shell commands. */
#ifndef MTK_STATUS_H
#define MTK_STATUS_H

#include <json-c/json.h>
#include <time.h>
#include "read-ring.h"

typedef struct json_object Json;

#define COUNT(a) (sizeof(a) / sizeof(*(a)))
#define EACH(item, array) for (size_t item = 0; item < COUNT(array); item++)

static inline bool eq(const char *a, const char *b)
{
	return a && b && !strcmp(a, b);
}

static inline uint64_t now_ms(void)
{
	struct timespec t;
	if (clock_gettime(CLOCK_MONOTONIC, &t)) exit(1);
	return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

static inline bool directory(const char *path)
{
	struct stat st;
	return !stat(path, &st) && S_ISDIR(st.st_mode);
}

/* cap includes the terminating byte. Reject oversized reads and short errors. */
static inline ssize_t bounded(const char *path, void *buf, size_t cap)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
	if (fd < 0) return -1;
	size_t n = 0;
	while (n < cap) {
		ssize_t got = read(fd, (char *)buf + n, cap - n);
		if (got < 0 && errno == EINTR) continue;
		if (!got) break;
		if (got < 0) { n = cap; break; }
		n += got;
	}
	close(fd);
	if (n == cap) return -1;
	((char *)buf)[n] = 0;
	return (ssize_t)n;
}

static inline bool read_text(const char *path, char *s, size_t cap)
{
	ssize_t n = bounded(path, s, cap);
	if (n >= 0 && !memchr(s, 0, n)) return true;
	*s = 0;
	return false;
}

static inline bool exact(const char *path, const char *expected)
{
	char value[64];
	return read_text(path, value, sizeof(value)) && eq(value, expected);
}

static inline bool decimal(const char *s, uint64_t *value)
{
	uint64_t v = 0;
	if (!*s) return false;
	for (unsigned i = 0; s[i]; i++) {
		unsigned digit = (unsigned char)s[i] - '0';
		if (i >= 20 || digit > 9 || v > (UINT64_MAX - digit) / 10) return false;
		v = v * 10 + digit;
	}
	*value = v;
	return true;
}

static inline Json *parse_object(const char *s)
{
	struct json_tokener *parser = json_tokener_new_ex(24);
	if (!parser) return NULL;
	json_tokener_set_flags(parser, JSON_TOKENER_STRICT);
	Json *obj = json_tokener_parse_ex(parser, s, (int)strlen(s) + 1);
	json_tokener_free(parser);
	if (json_object_is_type(obj, json_type_object)) return obj;
	json_object_put(obj);
	return NULL;
}

static inline Json *request(void)
{
	char buf[4096];
	Json *in = !isatty(STDIN_FILENO) && fgets(buf, sizeof(buf), stdin) ?
	           parse_object(buf) : json_object_new_object();
	if (in) json_object_object_del(in, "ubus_rpc_session");
	return in;
}

static inline int reply(Json *out)
{
	puts(out ? json_object_to_json_string_ext(out, JSON_C_TO_STRING_PLAIN) : "{}");
	json_object_put(out);
	return 0;
}

static inline Json *field(Json *obj, const char *name)
{
	Json *v = NULL;
	if (obj && json_object_is_type(obj, json_type_object))
		json_object_object_get_ex(obj, name, &v);
	return v;
}

static inline const char *string(Json *obj, const char *name)
{
	Json *v = field(obj, name);
	if (!json_object_is_type(v, json_type_string)) return NULL;
	const char *s = json_object_get_string(v);
	return strlen(s) == (size_t)json_object_get_string_len(v) ? s : NULL;
}

static inline bool yes(Json *obj, const char *name)
{
	Json *v = field(obj, name);
	return json_object_is_type(v, json_type_boolean) && json_object_get_boolean(v);
}

static inline void add(Json *obj, const char *key, Json *val)
{
	json_object_object_add(obj, key, val);
}

static inline void text(Json *obj, const char *key, const char *s)
{
	add(obj, key, s ? json_object_new_string(s) : NULL);
}

static inline void flag(Json *obj, const char *key, bool value)
{
	add(obj, key, json_object_new_boolean(value));
}

static inline void num(Json *obj, const char *key, uint64_t value)
{
	add(obj, key, json_object_new_uint64(value));
}

static inline void digits(Json *obj, const char *key, unsigned __int128 value)
{
	char buf[41], *p = buf + sizeof(buf);
	*--p = 0;
	do { *--p = '0' + value % 10; } while ((value /= 10));
	text(obj, key, p);
}

/* Ring reader drops the nonblocking shared lock before allocating any JSON. */
static inline Json *series(const struct target *t, bool as_strings)
{
	Json *rows = json_object_new_array_ext(t->count);
	for (unsigned i = 0; i < t->count; i++) {
		const struct sample *point = &t->points[i];
		Json *row = json_object_new_array_ext(3);
		json_object_array_add(row, json_object_new_uint64(point->ms));
		uint64_t values[] = { point->first, point->second };
		EACH(j, values) {
			char buf[24];
			if (as_strings) snprintf(buf, sizeof(buf), "%" PRIu64, values[j]);
			json_object_array_add(row, as_strings ? json_object_new_string(buf) :
			                      json_object_new_uint64(values[j]));
		}
		json_object_array_add(rows, row);
	}
	return rows;
}

/* Strict four-line debugfs ABI. Never emit identifiers or partial totals. */
static inline bool consume(char **cursor, const char *prefix)
{
	size_t len = strlen(prefix);
	if (strncmp(*cursor, prefix, len)) return false;
	*cursor += len;
	return true;
}

static inline bool next_line_u64(char **cursor, uint64_t *out)
{
	char *line = strsep(cursor, "\n");
	return *cursor && decimal(line, out);
}

struct direction {
	unsigned active, stale;
	unsigned __int128 bytes, packets;
};

static inline bool parse_sa(char *p, struct direction dir[2])
{
	while (*p) {
		if (!consume(&p, "XFRM STATE: spi 0x")) return false;
		size_t n = strspn(p, "0123456789abcdef");
		if (!n || n > 8) return false;
		p += n;
		if (!consume(&p, ", cdrt_idx")) return false;
		n = strspn(p, " ");
		if (!n || n > 3) return false;
		p += n;
		n = strspn(p, "0123456789");
		if (!n || n > 10) return false;
		p += n;
		bool rx = consume(&p, ": INBOUND\n");
		if (!rx && !consume(&p, ": OUTBOUND\n")) return false;
		bool active = consume(&p, "\tState: configured\n");
		if (!active && !consume(&p, "\tState: rekey-required\n")) return false;
		uint64_t bytes, packets;
		if (!consume(&p, "\tHost bytes: ") || !next_line_u64(&p, &bytes) ||
		    !consume(&p, "\tHost packets (TX submitted / RX delivered): ") ||
		    !next_line_u64(&p, &packets)) return false;
		if (active) {
			dir[rx].active++;
			dir[rx].bytes += bytes;
			dir[rx].packets += packets;
		} else dir[rx].stale++;
	}
	return true;
}

static inline void inline_counts(Json *out, bool detail)
{
	struct direction dir[2] = {0};
	char *buf = malloc(65537);
	bool valid = buf && read_text("/sys/kernel/debug/mtk_crypto/xfrm_params", buf, 65537) &&
	             parse_sa(buf, dir);
	free(buf);
	flag(out, "sa_valid", valid);
	if (!valid) return;
	num(out, "sa", dir[0].active + dir[1].active);
	num(out, "stale", dir[0].stale + dir[1].stale);
	if (!detail) return;
	Json *result = json_object_new_object();
	EACH(i, dir) {
		Json *d = json_object_new_object();
		num(d, "sa", dir[i].active);
		num(d, "stale", dir[i].stale);
		digits(d, "bytes", dir[i].bytes);
		digits(d, "packets", dir[i].packets);
		add(result, i ? "rx" : "tx", d);
	}
	add(out, "ipsec", result);
}

/* Preserve exact u64 text, including leading zeros. Require one trailing LF. */
static inline bool counters(char *row, char **values, size_t count)
{
	for (size_t i = 0; i < count; i++) {
		uint64_t value;
		values[i] = strsep(&row, i + 1 == count ? "\n" : " ");
		if (!row || !decimal(values[i], &value)) return false;
	}
	return !*row;
}

static inline const char *gcm_row(char *row, char *values[7])
{
	static const char *const states[] = {"ready","off","failed","reset","quarantine","testing"};
	char *state = strsep(&row, " ");
	if (!row || !counters(row, values, 7)) return NULL;
	EACH(i, states)
		if (eq(state, states[i])) return states[i];
	return NULL;
}
#endif
