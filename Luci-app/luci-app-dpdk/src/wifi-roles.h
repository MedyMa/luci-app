// SPDX-License-Identifier: GPL-2.0-only
/* Resolve one mirror source. No forwarding, packet sockets or policy writes. */
#ifndef DPDK_WIFI_ROLES_H
#define DPDK_WIFI_ROLES_H
#include <ctype.h>
#include <net/if.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <libubox/blobmsg.h>
#include <libubus.h>

static const char *const aps[] = { "ra0", "rai0", "rax0" };
static const char *const roles[] = { "lan", "wan", "apbridge" };

struct role {
	char name[IFNAMSIZ];
	unsigned index;
	bool seen, up;
};

struct snapshot {
	struct role role[3];
	unsigned master;
	bool valid;
};

static inline unsigned device(const char *name)
{
	if (!name || (!isalnum((unsigned char)*name) && *name != '_') || strlen(name) >= IFNAMSIZ ||
	    !strcmp(name, "lo"))
		return 0;
	for (const unsigned char *s = (const unsigned char *)name; *s; s++)
		if (!isalnum(*s) && *s != '_' && *s != '-' && *s != '.')
			return 0;
	return if_nametoindex(name);
}

static void on_dump(struct ubus_request *req, int type, struct blob_attr *msg)
{
	static const struct blobmsg_policy list = {
		.name = "interface", .type = BLOBMSG_TYPE_ARRAY
	};
	static const struct blobmsg_policy attrs[] = {
		{ .name = "interface", .type = BLOBMSG_TYPE_STRING },
		{ .name = "up", .type = BLOBMSG_TYPE_BOOL },
		{ .name = "device", .type = BLOBMSG_TYPE_STRING },
		{ .name = "l3_device", .type = BLOBMSG_TYPE_STRING }
	};
	struct snapshot *out = req->priv;
	struct blob_attr *array = NULL, *item;
	size_t rem;

	(void)type;
	out->valid = false;
	if (!msg || blobmsg_parse(&list, 1, &array, blob_data(msg), blob_len(msg)) || !array)
		return;
	blobmsg_for_each_attr(item, array, rem) {
		struct blob_attr *tb[4];
		if (blobmsg_type(item) != BLOBMSG_TYPE_TABLE ||
		    blobmsg_parse(attrs, 4, tb, blobmsg_data(item), blobmsg_data_len(item)) || !tb[0])
			return;
		const char *logical = blobmsg_get_string(tb[0]);
		unsigned i = !strcmp(logical, "lan") ? 0 : !strcmp(logical, "wan") ? 1 : 2;
		struct role *r = &out->role[i];
		bool up = tb[1] && blobmsg_get_bool(tb[1]);
		if (i == 2 && (!up || !out->master))
			continue;
		if (i < 2 && r->seen)
			return;
		if (i < 2)
			r->seen = true;
		/* A bridge may have several logical aliases (e.g. IPv6).
		 * Deduplicate by kernel device, never by logical role name. */
		for (unsigned j = 2; j <= 3; j++) {
			if (!tb[j])
				continue;
			const char *name = blobmsg_get_string(tb[j]);
			unsigned index = device(name);
			if (!index)
				continue;
			if (i < 2 || (up && index == out->master)) {
				r->index = index;
				r->up = up;
				strcpy(r->name, name);
			}
			break;
		}
	}
	out->valid = rem == 0;
}

static inline bool forwarding(const struct role *r, const unsigned indices[3])
{
	char path[96], state[16];
	if (!r->up || !r->index || device(r->name) != r->index)
		return false;
	snprintf(path, sizeof(path), "/sys/class/net/%s/flags", r->name);
	FILE *f = fopen(path, "re");
	if (!f)
		return false;
	unsigned flags;
	bool enabled = fscanf(f, "%x", &flags) == 1 && (flags & IFF_UP);
	fclose(f);
	if (!enabled)
		return false;
	snprintf(path, sizeof(path), "/sys/class/net/%s/operstate", r->name);
	f = fopen(path, "re");
	if (!f)
		return false;
	bool up = fgets(state, sizeof(state), f) &&
		(!strcmp(state, "up\n") || !strcmp(state, "unknown\n"));
	fclose(f);
	if (!up)
		return false;
	for (unsigned i = 0; i < 3; i++) {
		snprintf(path, sizeof(path), "/sys/class/net/%s/brif/%s/state", r->name, aps[i]);
		f = fopen(path, "re");
		if (!f)
			return false;
		bool live = fgets(state, sizeof(state), f) && !strcmp(state, "3\n");
		fclose(f);
		if (!live || device(aps[i]) != indices[i])
			return false;
	}
	return device(r->name) == r->index;
}

#endif
