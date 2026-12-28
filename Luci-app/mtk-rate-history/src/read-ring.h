// SPDX-License-Identifier: GPL-2.0-only
// Optional history snapshot for device identities already selected by status.
#ifndef MTK_READ_RING_H
#define MTK_READ_RING_H
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>
#include "history.h"

struct target {
	const char *role;
	struct key key;
	uint64_t now;
	unsigned count;
	struct sample points[NET_COUNT];
};

static inline bool number(const char *s, uint64_t *out)
{
	size_t n = strspn(s, "0123456789");
	if (!n || n > 20 || s[n]) return false;
	errno = 0;
	*out = strtoull(s, NULL, 10);
	return !errno && *out;
}

static inline bool target_net(struct target *t, char **args)
{
	const char *role = args[0], *name = args[1];
	struct stat st;
	bool lab = !strcmp(role, "dpdklab0") || !strcmp(role, "dpdklab1") ||
	           !strcmp(role, "dpdkmirror0");
	if (!lab && strcmp(role, "lan") && strcmp(role, "wan") && strcmp(role, "uplink"))
		return false;
	if (!*name || strlen(name) >= IFNAMSIZ ||
	    !number(args[2], &t->key.id) || !number(args[3], &t->now) ||
	    stat(lab ? LAB : "/proc/self/ns/net", &st)) return false;
	t->role = role;
	t->key.ns = st.st_ino;
	strcpy(t->key.name, name);
	return true;
}

static inline bool target_aes(struct target *t, char **args)
{
	struct stat st;
	if ((strcmp(args[1], "cpu") && strcmp(args[1], "auto")) ||
	    !number(args[0], &t->now) || stat(EIP, &st)) return false;
	t->role = "eip";
	t->key.id = st.st_ino;
	strcpy(t->key.name, args[1]);
	return true;
}

static inline void read_ring(int fd, struct target *t, unsigned i)
{
	const struct slot *s = &slots[i];
	unsigned cap = i ? NET_COUNT : AES_COUNT;
	unsigned n = s->count;
	if (s->key.id != t->key.id || s->key.ns != t->key.ns ||
	    memcmp(s->key.name, t->key.name, IFNAMSIZ) ||
	    !n || n > cap || s->next >= cap || (n < cap && s->next != n)) return;

	struct sample raw[NET_COUNT];
	size_t pos = i ? AES_COUNT + (i-1)*NET_COUNT : 0;
	size_t len = n * sizeof(*raw);
	if (pread(fd, raw, len, base + pos*sizeof(*raw)) != (ssize_t)len) return;
	unsigned head = n == cap ? s->next : 0;
	t->count = 0;
	for (unsigned j = 0; j < n; j++) {
		struct sample p = raw[(head+j) % cap];
		if (!p.ms || p.ms > t->now || t->now - p.ms > (i ? 305000 : 63000)) continue;
		if (t->count) {
			struct sample prev = t->points[t->count-1];
			if (p.ms <= prev.ms || p.first < prev.first || p.second < prev.second)
				t->count = 0;
		}
		t->points[t->count++] = p;
	}
	if (t->count && t->now - t->points[t->count-1].ms > (i ? 15000 : 10000))
		t->count = 0;
}

static inline void snapshot(struct target *targets, unsigned n, bool crypto)
{
	int fd = open(HISTORY_PATH, O_RDONLY|O_CLOEXEC|O_NOFOLLOW|O_NONBLOCK);
	if (fd < 0) return;
	struct stat st;
	size_t len = crypto ? sizeof(*slots) : base;
	if (!flock(fd, LOCK_SH|LOCK_NB) && !fstat(fd, &st) && S_ISREG(st.st_mode) &&
	    st.st_size == (off_t)size && pread(fd, slots, len, 0) == (ssize_t)len) {
		for (unsigned i = crypto ? 0 : 1; i < (crypto ? 1 : MAX_ROWS); i++)
			for (unsigned j = 0; j < n; j++)
				read_ring(fd, &targets[j], i);
	}
	close(fd); /* Never block the writer on RPC output. */
}

#endif
