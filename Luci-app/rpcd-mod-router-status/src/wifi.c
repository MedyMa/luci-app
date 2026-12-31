// SPDX-License-Identifier: Apache-2.0
/* Single-cycle Wi-Fi reducer. No raw driver text is retained or exported. */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "cache.h"

#define HISTORY_LIMIT 12000
#define BLOCK_SIZE 128
#define EXACT_MAX UINT64_C(9007199254740991)
#define NAME_SIZE 256
#define LINE_SIZE 512
#define PREV "wifi-prev.tsv"
#define HIST "wifi-history.tsv"
#define TEMP "wifi-temperatures.tsv"

int metrics(void);

static bool number(const char *s, uint64_t *v)
{
	char *end;
	if (!isdigit((unsigned char)*s) || strlen(s) > 20)
		return false;
	errno = 0;
	*v = strtoull(s, &end, 10);
	return !errno && !*end;
}

static bool radio_name(const char *s)
{
	if (!*s || strlen(s) >= NAME_SIZE)
		return false;
	for (; *s; s++)
		if (!isalnum((unsigned char)*s) && !strchr("_.-", *s))
			return false;
	return true;
}

/* Drop oversized or malformed lines as a whole, never parse their suffix. */
static bool record(FILE *fp, char *line, char **fields, unsigned count)
{
	int status;
	while ((status = text_line(fp, line, LINE_SIZE))) {
		char *p = line;
		unsigned i;
		if (status < 0)
			continue;
		for (i = 0; i < count && p; i++)
			fields[i] = strsep(&p, "\t");
		if (i == count && !p)
			return true;
	}
	return false;
}

static bool percent(const char *s)
{
	if (!strcmp(s, "-"))
		return true;
	if (!isdigit((unsigned char)*s) || (*s == '0' && isdigit((unsigned char)s[1])))
		return false;
	unsigned value = 0;
	while (isdigit((unsigned char)*s)) {
		value = value * 10 + (*s++ - '0');
		if (value > 100)
			return false;
	}
	if (*s == '.' && isdigit((unsigned char)s[1])) {
		s++;
		while (isdigit((unsigned char)*s)) {
			if (value == 100 && *s != '0')
				return false;
			s++;
		}
	}
	return !*s;
}

/* Keep each radio's most recent segment in place. A clock rollback to a
 * previously visited bucket starts another segment, just like the TSV reader. */
struct point {
	struct point *newer, *older;
	uint64_t bucket;
	char *name;
	uint16_t offset, room;
};
struct history {
	struct point *head[256];
	/* Grow in stable blocks so a small cache only allocates its live rows. */
	struct point *blocks[(HISTORY_LIMIT + BLOCK_SIZE - 1) / BLOCK_SIZE];
	size_t count;
	uint64_t cutoff;
	bool json;
	unsigned emitted;
};

static struct point *slot(struct history *h, size_t index)
{
	index %= HISTORY_LIMIT;
	return &h->blocks[index / BLOCK_SIZE][index % BLOCK_SIZE];
}

static unsigned hash_name(const char *s)
{
	unsigned h = 0;
	while (*s)
		h = h * 33 + (unsigned char)*s++;
	return h & 255;
}

static void discard(struct history *h, struct point *p)
{
	if (p->newer)
		p->newer->older = p->older;
	else
		h->head[hash_name(p->name)] = p->older;
	if (p->older)
		p->older->newer = p->newer;
	free(p->name);
}

static void emit(struct history *h, const char *text)
{
	if (h->emitted >= HISTORY_LIMIT)
		return;
	if (h->emitted)
		putchar(',');
	fputs(text, stdout);
	h->emitted++;
}

static bool append(struct history *h, uint64_t at, const char *name, uint64_t rx,
		   uint64_t tx, const char *fail, const char *crc)
{
	unsigned key = hash_name(name);
	uint64_t bucket = at / 300;
	struct point *p;
	char text[LINE_SIZE + 32];
	int n;
	if (h->json)
		n = snprintf(text, sizeof(text), "[%"PRIu64",\"%s\",%"PRIu64",%"PRIu64",%s,%s]",
			     at, name, rx, tx, *fail == '-' ? "null" : fail, *crc == '-' ? "null" : crc);
	else
		n = snprintf(text, sizeof(text), "%"PRIu64"\t%s\t%"PRIu64"\t%"PRIu64"\t%s\t%s\n",
			     at, name, rx, tx, fail, crc);
	if (n < 0 || (size_t)n >= sizeof(text))
		return false;
	for (p = h->head[key]; p && strcmp(p->name, name); p = p->older) {}
	size_t len = strlen(name) + 1, room = (size_t)n + 1;
	bool replace = p && (h->json || p->bucket == bucket);
	if (replace && p->room >= room) {
		if (h->json && p->bucket != bucket)
			emit(h, p->name + p->offset);
		memcpy(p->name + p->offset, text, room);
		p->bucket = bucket;
		return true;
	}
	/* Historical points arrive interleaved. Reserve one normal-sized row
	 * per radio for the RPC, but keep the larger writer ring tightly packed. */
	if (h->json && room < 96) room = 96;
	char *data = malloc(len + room);
	if (!data)
		return false;
	memcpy(data, name, len);
	memcpy(data + len, text, n + 1);
	if (replace) {
		if (h->json && p->bucket != bucket)
			emit(h, p->name + p->offset);
		free(p->name);
	} else {
		size_t block = (h->count % HISTORY_LIMIT) / BLOCK_SIZE;
		if (!h->blocks[block]) {
			h->blocks[block] = calloc(BLOCK_SIZE, sizeof(struct point));
			if (!h->blocks[block]) {
				free(data);
				return false;
			}
		}
		p = slot(h, h->count);
		if (h->count++ >= HISTORY_LIMIT)
			discard(h, p);
		p->newer = NULL;
		p->older = h->head[key];
		if (p->older)
			p->older->newer = p;
		h->head[key] = p;
	}
	p->name = data;
	p->offset = len;
	p->room = room;
	p->bucket = bucket;
	return true;
}

static bool load_history(struct history *h)
{
	char line[LINE_SIZE], *v[6];
	uint64_t at, rx, tx;
	FILE *fp = cache_open(HIST, HISTORY_LIMIT * LINE_SIZE);
	if (!fp)
		return errno == ENOENT;
	bool ok = true;
	while (h->emitted < HISTORY_LIMIT && record(fp, line, v, 6)) {
		if (number(v[0], &at) && at >= h->cutoff && radio_name(v[1]) &&
		    number(v[2], &rx) && number(v[3], &tx) && percent(v[4]) && percent(v[5]) &&
		    !append(h, at, v[1], rx, tx, v[4], v[5])) {
			ok = false;
			break;
		}
	}
	ok = ok && !ferror(fp);
	fclose(fp);
	return ok;
}

static void output(struct history *h, FILE *fp)
{
	size_t first = h->count > HISTORY_LIMIT ? h->count - HISTORY_LIMIT : 0;
	for (size_t i = first; i < h->count; i++) {
		const struct point *p = slot(h, i);
		const char *text = p->name + p->offset;
		if (h->json)
			emit(h, text);
		else
			fputs(text, fp);
	}
}

enum { TX_OK, TX_FAIL, RX_OK, RX_CRC, RX_BYTES, TX_BYTES, NCOUNTERS };
struct sample {
	char name[NAME_SIZE];
	uint64_t at, value[NCOUNTERS];
	bool valid[NCOUNTERS];
	int temperature;
};

static bool baseline(FILE *fp, const char *name, struct sample *s)
{
	char line[LINE_SIZE], *v[9];
	bool found = false;
	if (!fp)
		return false;
	rewind(fp);
	while (record(fp, line, v, 9)) {
		uint64_t at;
		if (strcmp(v[0], "P") || strcmp(v[1], name) || !number(v[2], &at))
			continue;
		found = true;
		s->at = at;
		for (int i = 0; i < NCOUNTERS; i++)
			s->valid[i] = number(v[i + 3], &s->value[i]);
	}
	return found && !ferror(fp);
}

static bool delta(const struct sample *s, const struct sample *old, int i, uint64_t *d)
{
	if (!s->valid[i] || !old->valid[i] || s->value[i] < old->value[i])
		return false;
	*d = s->value[i] - old->value[i];
	return *d <= EXACT_MAX;
}

static void ratio(char *out, const struct sample *s, const struct sample *old, int i)
{
	uint64_t ok, bad;
	if (delta(s, old, i, &ok) && delta(s, old, i + 1, &bad) && ok + bad)
		snprintf(out, 16, "%.1f", 100.0 * bad / (ok + bad));
	else
		strcpy(out, "-");
}

static bool update(struct history *h, FILE *prev, const struct sample *s)
{
	struct sample old = {0};
	uint64_t rx, tx;
	char fail[16], crc[16];
	if (!baseline(prev, s->name, &old))
		return !prev || !ferror(prev);
	if (s->at <= old.at || s->at - old.at > 300 ||
	    !delta(s, &old, RX_BYTES, &rx) || !delta(s, &old, TX_BYTES, &tx))
		return true;
	ratio(fail, s, &old, TX_OK);
	ratio(crc, s, &old, RX_OK);
	/* Round like printf("%.0f") with ties to even. Only differences, never
	 * the cumulative 64-bit counters, pass through floating point. */
	double elapsed = s->at - old.at;
	char a[32], b[32];
	snprintf(a, sizeof(a), "%.0f", rx / elapsed);
	snprintf(b, sizeof(b), "%.0f", tx / elapsed);
	return number(a, &rx) && number(b, &tx) && append(h, s->at, s->name, rx, tx, fail, crc);
}

static void parse_stat(struct sample *s, char *line)
{
	static const char *labels[] = {
		"Tx success", "Tx fail count", "Rx success", "Rx with CRC", "CurrentTemperature"
	};
	char *eq = strchr(line, '=');
	if (!eq)
		return;
	char *p = eq;
	while (p > line && isspace((unsigned char)p[-1])) p--;
	*p = 0;
	p = eq + 1;
	while (isspace((unsigned char)*p)) p++;
	for (size_t i = 0; i < sizeof(labels) / sizeof(labels[0]); i++) {
		if (strcmp(line, labels[i]))
			continue;
		if (i > RX_CRC) {
			uint64_t t;
			char *end = p + strlen(p);
			while (end > p && isspace((unsigned char)end[-1])) *--end = 0;
			s->temperature = number(p, &t) && t <= 150 ? (int)t : -1;
		} else {
			/* Never rescue a missing or negative count with the trailing PER. */
			char *end = p;
			while (isdigit((unsigned char)*end)) end++;
			bool suffix = !*end || *end == ',' || isspace((unsigned char)*end);
			*end = 0;
			s->valid[i] = suffix && number(p, &s->value[i]);
		}
		break;
	}
}

static bool field(char *out, size_t capacity, bool *valid)
{
	int c;
	size_t n = 0;
	while ((c = getc_unlocked(stdin)) != EOF && c) {
		if (n + 1 >= capacity)
			*valid = false;
		else
			out[n++] = c;
	}
	out[n] = 0;
	return c == 0;
}

static bool stats(struct sample *s)
{
	char line[1024];
	size_t n = 0;
	int c;
	while ((c = getc_unlocked(stdin)) != EOF) {
		if (!c || c == '\n') {
			if (n && n < sizeof(line)) {
				line[n] = 0;
				parse_stat(s, line);
			}
			n = 0;
			if (!c)
				return true;
		} else if (n < sizeof(line)) {
			line[n++] = c;
		}
	}
	return false;
}

static bool consume(struct history *h, uint64_t now, FILE *prev, FILE *next, FILE *temps)
{
	for (;;) {
		struct sample s = { .at = now, .temperature = -1 };
		bool valid = true;
		if (!field(s.name, sizeof(s.name), &valid))
			return false;
		if (!*s.name)
			return getc(stdin) == EOF && !ferror(stdin);
		if (!radio_name(s.name))
			valid = false;
		for (int i = RX_BYTES; i <= TX_BYTES; i++) {
			char bytes[32];
			if (!field(bytes, sizeof(bytes), &valid))
				return false;
			s.valid[i] = number(bytes, &s.value[i]);
		}
		if (!stats(&s))
			return false;
		if (!valid || !s.valid[RX_BYTES] || !s.valid[TX_BYTES])
			continue;
		if (s.temperature >= 0)
			fprintf(temps, "%"PRIu64"\t%s\t%d\n", now, s.name, s.temperature);
		fprintf(next, "P\t%s\t%"PRIu64, s.name, now);
		for (int i = 0; i < NCOUNTERS; i++) {
			if (s.valid[i])
				fprintf(next, "\t%"PRIu64, s.value[i]);
			else
				fputs("\t-1", next);
		}
		putc('\n', next);
		if (!update(h, prev, &s))
			return false;
	}
}

static bool collect(struct history *h, uint64_t now)
{
	const char *dest[] = { TEMP, PREV, HIST };
	char tmp[3][32] = { TEMP".XXXXXX", PREV".XXXXXX", HIST".XXXXXX" };
	FILE *f[3] = { NULL }, *prev = cache_open(PREV, 256 * LINE_SIZE);
	bool ok = false;
	int opened = 0;
	if (!prev && errno != ENOENT)
		return false;
	for (int i = 0; i < 3; i++) {
		int fd = mkstemp(tmp[i]);
		if (fd < 0)
			goto done;
		if (!(f[i] = fdopen(fd, "w"))) {
			close(fd);
			unlink(tmp[i]);
			goto done;
		}
		opened++;
	}
	if (consume(h, now, prev, f[1], f[0])) {
		output(h, f[2]);
		ok = true;
	}
done:
	if (prev)
		fclose(prev);
	for (int i = 0; i < opened; i++) {
		if (ferror(f[i])) ok = false;
		if (fclose(f[i])) ok = false;
	}
	for (int i = 0; i < opened; i++) {
		if (!ok || rename(tmp[i], dest[i])) {
			unlink(tmp[i]);
			ok = false;
		}
	}
	return ok;
}

int main(int argc, char **argv)
{
	if (argc == 2 && !strcmp(argv[1], "metrics"))
		return metrics();
	struct history h = { .json = argc == 3 && !strcmp(argv[1], "history") };
	uint64_t now = 0;
	if (!h.json && (argc != 4 || strcmp(argv[1], "sample") || !number(argv[3], &now)))
		return 1;
	h.cutoff = now > 86400 ? now - 86400 : 0;
	if (h.json)
		fputs("{\"interval\":300,\"points\":[", stdout);
	bool ok = chdir(argv[2]) == 0 && load_history(&h);
	if (h.json) {
		if (ok)
			output(&h, stdout);
		puts("]}");
	} else if (ok) {
		ok = collect(&h, now);
	}
	for (size_t i = 0; i < h.count && i < HISTORY_LIMIT; i++)
		free(slot(&h, i)->name);
	for (size_t i = 0; i < sizeof(h.blocks) / sizeof(h.blocks[0]); i++)
		free(h.blocks[i]);
	return h.json ? ferror(stdout) != 0 : !ok;
}
