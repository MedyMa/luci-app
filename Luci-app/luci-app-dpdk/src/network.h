// SPDX-License-Identifier: GPL-2.0-only
/* Discover interfaces from netifd only. Neither endpoint accepts a kernel
 * device name, namespace or path from rpcd. */
#ifndef DPDK_NETWORK_H
#define DPDK_NETWORK_H
#include <dirent.h>
#include <ifaddrs.h>
#include <linux/rtnetlink.h>
#include <netpacket/packet.h>
#include <sched.h>
#include <sys/socket.h>
#include <sys/time.h>
#include "wifi-roles.h"

#define MIRROR "dpdkmirror0"
#define NET "/sys/class/net/"
#define SAFE_INT (UINT64_C(1) << 53)
static const char *const lab_names[] = {"dpdklab0", "dpdklab1", MIRROR};

static bool valid_name(const char *s)
{
	if (!s || !(isalnum((unsigned char)*s) || *s == '_') || eq(s, "lo") || strlen(s) >= IFNAMSIZ)
		return false;
	for (; *s; s++)
		if (!isalnum((unsigned char)*s) && !strchr("_.-", *s)) return false;
	return true;
}

static bool wired_name(const char *s)
{
	const char *const prefixes[] = {"eth","lan","wan","sfp"};
	EACH(i, prefixes) {
		size_t n = strlen(prefixes[i]);
		if (strncmp(s, prefixes[i], n)) continue;
		s += n;
		s += strspn(s, "0123456789");
		return !*s || (s[0] == '.' && s[1] && !s[1 + strspn(s+1, "0123456789")]);
	}
	return false;
}

static bool wireless_name(const char *name)
{
	const char *const prefixes[] = {"ra","rax","rai","apcli","apclix","apclii","wlan","wds"};
	EACH(i, prefixes) {
		size_t n = strlen(prefixes[i]);
		if (!strncmp(name, prefixes[i], n) && name[n] && !name[n + strspn(name+n, "0123456789")])
			return true;
	}
	char path[64];
	snprintf(path, sizeof(path), NET "%s/wireless", name);
	return directory(path);
}

static bool interfaces(struct ubus_context *bus, struct snapshot *s)
{
	if (!bus) return false;
	if (DPDK_RADIO) {
		FILE *f = fopen(NET "ra0/master/ifindex", "re");
		if (f) {
			if (fscanf(f, "%u", &s->master) != 1) s->master = 0;
			fclose(f);
		}
	}
	struct blob_buf b = {0};
	uint32_t id;
	blob_buf_init(&b, 0);
	bool ok = b.head && !ubus_lookup_id(bus, "network.interface", &id) &&
	          !ubus_invoke(bus, id, "dump", b.head, on_dump, s, 1000) && s->valid;
	blob_buf_free(&b);
	return ok;
}

/* Fast LAN/WAN ticks need only the selected role, plus an optional WAN.
 * Custom AP bridges still require the complete dump to exclude aliases. */
static void on_interface(struct ubus_request *req, int type, struct blob_attr *msg)
{
	static const struct blobmsg_policy attrs[] = {
		{ "up", BLOBMSG_TYPE_BOOL }, { "device", BLOBMSG_TYPE_STRING },
		{ "l3_device", BLOBMSG_TYPE_STRING }
	};
	struct blob_attr *tb[3];
	struct role *r = req->priv;
	(void)type;
	if (!msg || blobmsg_parse(attrs, COUNT(attrs), tb, blob_data(msg), blob_len(msg)) ||
	    !tb[0] || !blobmsg_get_bool(tb[0])) return;
	for (unsigned i = 1; i < COUNT(tb); i++) {
		if (!tb[i]) continue;
		const char *name = blobmsg_get_string(tb[i]);
		if (!valid_name(name)) continue;
		unsigned index = if_nametoindex(name);
		if (!index) continue;
		strcpy(r->name, name);
		r->index = index;
		r->up = true;
		break;
	}
}

static bool live_role(struct ubus_context *bus, struct snapshot *s, int role)
{
	if (!bus) return false;
	if (role == 2) return interfaces(bus, s);
	const char *name = role ? "network.interface.wan" : "network.interface.lan";
	struct blob_buf b = {0};
	uint32_t id;
	blob_buf_init(&b, 0);
	bool ok = b.head && !ubus_lookup_id(bus, name, &id) &&
	          !ubus_invoke(bus, id, "status", b.head, on_interface, &s->role[role], 1000);
	blob_buf_free(&b);
	return ok;
}

static bool bridge_port(const char *parent, const char *name)
{
	char path[96];
	snprintf(path, sizeof(path), NET "%s/brif/%s/state", parent, name);
	return exact(path, "3\n");
}

static int radio_role(const struct snapshot *s)
{
	if (!s->master) return -1;
	bool lan = s->role[0].index == s->master, wan = s->role[1].index == s->master;
	if (lan && wan) return -1;
	int i = lan ? 0 : wan ? 1 : 2;
	return s->role[i].index == s->master && s->role[i].up ? i : -1;
}

struct link {
	char name[IFNAMSIZ];
	unsigned index, master, mtu;
	bool up, ether, sampled;
	uint64_t rx, tx, rx_packets, tx_packets;
};

static Json *reading(const struct link *p, uint64_t stamp, bool full, bool radio)
{
	Json *row = json_object_new_object();
	text(row, "name", p->name);
	num(row, "index", p->index);
	if (!full || DPDK_RADIO) num(row, "sampled", stamp);
	if (full) {
		flag(row, "up", p->up);
		num(row, "mtu", p->mtu);
		flag(row, "ready", p->up && !p->master && p->mtu == 1500);
		flag(row, "sample", p->up && p->ether && !wireless_name(p->name));
	}
	if (full && radio) {
		char name[IFNAMSIZ];
		if (!p->master) add(row, "master", NULL);
		else if (if_indextoname(p->master, name)) text(row, "master", name);
		else num(row, "master", p->master);
	}
	if (p->sampled) {
		if (!full || p->rx < SAFE_INT) num(row, "rx", p->rx);
		if (!full || p->tx < SAFE_INT) num(row, "tx", p->tx);
		if (radio || (DPDK_RADIO && !full)) {
			if (!full || p->rx_packets < SAFE_INT) num(row, "rx_packets", p->rx_packets);
			if (!full || p->tx_packets < SAFE_INT) num(row, "tx_packets", p->tx_packets);
		}
	}
	return row;
}

static void attach_radios(Json *port, const struct link *aps_seen[3], uint64_t stamp, bool full)
{
	Json *list = json_object_new_array();
	uint64_t rx = 0, tx = 0;
	EACH(i, aps) {
		json_object_array_add(list, reading(aps_seen[i], stamp, full, true));
		rx += aps_seen[i]->rx;
		tx += aps_seen[i]->tx;
	}
	add(port, "wireless", list);
	if (!field(port, "name")) {
		text(port, "name", "三频汇总");
		num(port, "index", 0);
		num(port, "sampled", stamp);
		num(port, "rx", rx);
		num(port, "tx", tx);
		if (full) {
			flag(port, "up", true);
			flag(port, "sample", false);
		}
	}
}

/* The one-second read visits /proc/net/dev once and keeps at most five
 * counters. No address dump, service discovery, history or driver probing. */
static bool live_link(struct link *p, const char *name, unsigned index)
{
	if (!index || !valid_name(name)) return false;
	char path[64], state[32], flags[32];
	snprintf(path, sizeof(path), NET "%s/flags", name);
	if (!read_text(path, flags, sizeof(flags)) || !(strtoul(flags, NULL, 16) & IFF_UP)) return false;
	snprintf(path, sizeof(path), NET "%s/operstate", name);
	if (!read_text(path, state, sizeof(state)) ||
	    (!eq(state, "up\n") && !eq(state, "unknown\n"))) return false;
	strcpy(p->name, name);
	p->index = index;
	return true;
}

static void live_counters(struct link *links, size_t n)
{
	FILE *f = fopen("/proc/net/dev", "re");
	if (!f) return;
	char buf[512];
	size_t remaining = 0;
	for (size_t i = 0; i < n; i++) remaining += !!links[i].index;
	while (remaining && fgets(buf, sizeof(buf), f)) {
		if (!strchr(buf, '\n')) break;
		char *p = buf + strspn(buf, " \t"), *name = strsep(&p, ":");
		if (!p || !*name) continue;
		for (size_t i = 0; i < n; i++) {
			struct link *r = &links[i];
			if (!r->index || r->sampled || !eq(name, r->name)) continue;
			char *cursor = p;
			uint64_t v[16];
			unsigned j = 0;
			for (; j < COUNT(v); j++) {
				if (!cursor) break;
				cursor += strspn(cursor, " \t");
				char *token = strsep(&cursor, " \t\n");
				if (!decimal(token, &v[j])) break;
			}
			if (j == COUNT(v) && cursor && !cursor[strspn(cursor, " \t\n")]) {
				r->rx = v[0]; r->rx_packets = v[1]; r->tx = v[8]; r->tx_packets = v[9];
				r->sampled = true;
				remaining--;
				if (!i && n > 1 && !links[1].sampled && links[1].index == r->index) {
					links[1] = *r;
					remaining--;
				}
			}
			break;
		}
	}
	fclose(f);
}

static void live_uplink(struct link *link, const struct role *wan, unsigned index)
{
	struct link parent = {0};
	if (!wan->up || !index || !live_link(&parent, wan->name, wan->index)) return;
	if (index == wan->index) { *link = parent; return; }
	char dir[64];
	snprintf(dir, sizeof(dir), NET "%s/brif", wan->name);
	DIR *d = opendir(dir);
	if (!d) return;
	struct dirent *entry;
	while ((entry = readdir(d))) {
		const char *name = entry->d_name;
		if (wired_name(name) && device(name) == index && live_link(link, name, index)) break;
	}
	closedir(d);
}

static Json *rates_read(Json *in)
{
	Json *out = json_object_new_object();
	const char *source = string(in, "source");
	bool wireless = DPDK_RADIO && yes(in, "wireless");
	bool total = wireless && eq(source, "radios");
	int role = eq(source, "lan") ? 0 : eq(source, "wan") ? 1 :
	           wireless && eq(source, "apbridge") ? 2 : -1;
	if (wireless) num(out, "radio_schema", 1);
	if (!total && role < 0) return out;
	struct snapshot s = {0};
	struct link links[5] = {0}, *main_port = &links[0], *wire = &links[1];
	const struct link *radios[3] = {links+2, links+3, links+4};
	if (!total) {
		struct ubus_context *bus = ubus_connect(NULL);
		int hint = DPDK_RADIO ? json_object_get_int(field(in, "uplink")) : 0;
		bool ok = live_role(bus, &s, role);
		if (ok && !role && hint > 0) live_role(bus, &s, 1);
		if (bus) ubus_free(bus);
		struct role *r = &s.role[role];
		if (!ok || !r->up || (role == 2 && radio_role(&s) != role) ||
		    !live_link(main_port, r->name, r->index)) return out;
		if (hint > 0 && role < 2) live_uplink(wire, &s.role[1], hint);
	}
	if (wireless) {
		EACH(i, aps)
			if ((!total && !bridge_port(main_port->name, aps[i])) ||
			    !live_link(&links[2+i], aps[i], device(aps[i]))) return out;
	}
	live_counters(links, wireless ? 5 : 2);
	uint64_t stamp = now_ms();
	if (!total && (!main_port->sampled || if_nametoindex(main_port->name) != main_port->index)) return out;
	if (wireless) {
		EACH(i, aps)
			if (!radios[i]->sampled || device(aps[i]) != radios[i]->index ||
			    (!total && !bridge_port(main_port->name, aps[i]))) return out;
	}
	if (!total) {
		json_object_put(out);
		out = reading(main_port, stamp, false, false);
		if (wireless) num(out, "radio_schema", 1);
	}
	if (wireless) attach_radios(out, radios, stamp, false);
	const struct role *wan = &s.role[1];
	if (wire->sampled && if_nametoindex(wan->name) == wan->index && if_nametoindex(wire->name) == wire->index &&
	    (wire->index == wan->index || bridge_port(wan->name, wire->name))) {
		Json *row = reading(wire, stamp, false, false);
		text(row, "parent", wan->name);
		num(row, "parent_index", wan->index);
		add(out, "uplink", row);
	}
	return out;
}

/* RTM_GETLINK provides one coherent flags/identity/stats64 dump without
 * spawning ip or materializing the JSON for every device. */
struct links {
	const struct snapshot *wanted;
	struct link data[COUNT(roles) + COUNT(aps)], best;
	bool need_uplink;
	unsigned n;
	uint64_t stamp;
};

/* Keep LAN, WAN, the AP bridge, three radios and at most one eligible
 * uplink. Unrelated VLANs and container devices never fill this table. */
static void keep_link(struct links *all, const struct link *p)
{
	bool keep = false;
	if (!all->wanted) {
		EACH(i, lab_names) keep |= eq(p->name, lab_names[i]);
	} else {
		EACH(i, roles) keep |= p->index == all->wanted->role[i].index;
		EACH(i, aps) keep |= eq(p->name, aps[i]);
		const struct role *wan = &all->wanted->role[1];
		if (all->need_uplink && wan->up && wan->index && p->master == wan->index &&
		    p->up && p->sampled && p->ether && p->rx < SAFE_INT && p->tx < SAFE_INT &&
		    wired_name(p->name) && !wireless_name(p->name) && bridge_port(wan->name, p->name)) {
			struct link *best = &all->best;
			if (!best->index || p->rx+p->tx > best->rx+best->tx ||
			    (p->rx+p->tx == best->rx+best->tx && strcmp(p->name, best->name)<0))
				*best = *p;
		}
	}
	if (keep && all->n < COUNT(all->data)) all->data[all->n++] = *p;
}

static void parse_link(struct links *all, struct nlmsghdr *msg)
{
	struct ifinfomsg *info = NLMSG_DATA(msg);
	struct link p = {
		.index = info->ifi_index, .ether = info->ifi_type == 1,
		.up = (info->ifi_flags & IFF_UP) && (info->ifi_flags & (1U << 16)) /* LOWER_UP */
	};
	int len = IFLA_PAYLOAD(msg);
	for (struct rtattr *a = IFLA_RTA(info); RTA_OK(a, len); a = RTA_NEXT(a, len)) {
		void *data = RTA_DATA(a);
		size_t n = RTA_PAYLOAD(a);
		if (a->rta_type == IFLA_IFNAME && n && n <= IFNAMSIZ && !((char *)data)[n-1])
			memcpy(p.name, data, n);
		else if (a->rta_type == IFLA_MTU && n == sizeof(p.mtu)) memcpy(&p.mtu, data, n);
		else if (a->rta_type == IFLA_MASTER && n == sizeof(p.master)) memcpy(&p.master, data, n);
		else if (a->rta_type == IFLA_STATS64 && n >= 4*sizeof(uint64_t)) {
			uint64_t v[4];
			memcpy(v, data, sizeof(v));
			p.rx_packets = v[0]; p.tx_packets = v[1]; p.rx = v[2]; p.tx = v[3];
			p.sampled = true;
		} else if (a->rta_type == IFLA_STATS && !p.sampled && n >= 4*sizeof(uint32_t)) {
			uint32_t v[4];
			memcpy(v, data, sizeof(v));
			p.rx_packets = v[0]; p.tx_packets = v[1]; p.rx = v[2]; p.tx = v[3];
			p.sampled = true;
		}
	}
	if (valid_name(p.name) && p.index) keep_link(all, &p);
}

static bool link_dump(struct links *all)
{
	struct { struct nlmsghdr header; struct ifinfomsg msg; } req = {
		.header = {.nlmsg_len = sizeof(req), .nlmsg_type = RTM_GETLINK,
		           .nlmsg_flags = NLM_F_REQUEST | NLM_F_DUMP, .nlmsg_seq = 1}
	};
	int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_ROUTE);
	if (fd < 0) return false;
	struct timeval timeout = { .tv_sec = 1 };
	bool ok = false;
	struct sockaddr_nl kernel = { .nl_family = AF_NETLINK };
	if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
	    sendto(fd, &req, sizeof(req), 0, (void *)&kernel, sizeof(kernel)) != sizeof(req)) goto done;
	for (;;) {
		union { struct nlmsghdr align; char bytes[32768]; } buf;
		struct sockaddr_nl peer = {0};
		socklen_t addrlen = sizeof(peer);
		ssize_t len = recvfrom(fd, buf.bytes, sizeof(buf.bytes), MSG_TRUNC, (void *)&peer, &addrlen);
		if (len <= 0 || (size_t)len > sizeof(buf.bytes) || peer.nl_pid) goto done;
		for (struct nlmsghdr *msg = (void *)buf.bytes; NLMSG_OK(msg, len); msg = NLMSG_NEXT(msg, len)) {
			if (msg->nlmsg_seq != 1 || (msg->nlmsg_flags & NLM_F_DUMP_INTR)) goto done;
			if (msg->nlmsg_type == NLMSG_DONE) {
				int rc = 0;
				if (NLMSG_PAYLOAD(msg, 0) >= sizeof(rc)) memcpy(&rc, NLMSG_DATA(msg), sizeof(rc));
				ok = rc == 0;
				goto done;
			}
			if (msg->nlmsg_type != RTM_NEWLINK ||
			    msg->nlmsg_len < NLMSG_LENGTH(sizeof(struct ifinfomsg))) goto done;
			parse_link(all, msg);
		}
		if (len) goto done;
	}
done:
	all->stamp = now_ms();
	close(fd);
	return ok;
}

static const struct link *find_link(const struct links *all, const char *name)
{
	for (unsigned i = 0; i < all->n; i++)
		if (eq(name, all->data[i].name)) return all->data+i;
	return NULL;
}

static Json *uplink(const struct links *all, const struct link *wan)
{
	if (!wan->up) return NULL;
	char path[64];
	snprintf(path, sizeof(path), NET "%s/brif", wan->name);
	const struct link *best = NULL;
	if (!directory(path)) {
		snprintf(path, sizeof(path), NET "%s/bridge", wan->name);
		if (!strncmp(wan->name, "br-", 3) || directory(path) ||
		    !wan->sampled || wan->rx >= SAFE_INT || wan->tx >= SAFE_INT) return NULL;
		best = wan;
	} else {
		if (all->best.index && all->best.master == wan->index &&
		    device(all->best.name) == all->best.index && bridge_port(wan->name, all->best.name))
			best = &all->best;
	}
	if (!best) return NULL;
	Json *row = reading(best, all->stamp, true, false);
	text(row, "parent", wan->name);
	num(row, "parent_index", wan->index);
	return row;
}

static void lab_ports(Json *ports, struct links *all)
{
	int lab = open(LAB, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
	if (lab < 0) return;
	int home = open("/proc/self/ns/net", O_RDONLY | O_CLOEXEC);
	if (home >= 0 && !setns(lab, CLONE_NEWNET)) {
		*all = (struct links){0};
		struct ifaddrs *addrs = NULL;
		if (link_dump(all) && !getifaddrs(&addrs)) {
			EACH(i, lab_names) {
				const struct link *p = find_link(all, lab_names[i]);
				if (!p) continue;
				Json *row = reading(p, all->stamp, true, false);
				if (!eq(p->name, MIRROR)) {
					bool same = false, addressed = false;
					for (struct ifaddrs *a = addrs; a; a = a->ifa_next) {
						if (!a->ifa_addr || !eq(a->ifa_name, p->name)) continue;
						if (a->ifa_addr->sa_family == AF_PACKET)
							same = ((struct sockaddr_ll *)a->ifa_addr)->sll_ifindex == (int)p->index;
						else addressed = true;
					}
					flag(row, "unaddressed", same && !addressed);
					flag(row, "ready", yes(row, "ready") && same && !addressed && p->ether);
				}
				add(ports, p->name, row);
			}
			freeifaddrs(addrs);
		}
		if (setns(home, CLONE_NEWNET)) _exit(1);
	}
	if (home >= 0) close(home);
	close(lab);
}

static Json *isolated_ports(bool isolated)
{
	if (!isolated) return NULL;
	struct links all = {0};
	Json *ports = json_object_new_object();
	lab_ports(ports, &all);
	return ports;
}

static Json *port_status(struct ubus_context *bus, bool isolated, Json **wire, const char **wifi)
{
	struct snapshot s = {0};
	bool resolved = interfaces(bus, &s);
	if (!resolved) memset(&s, 0, sizeof(s));
	struct links all = { .wanted = &s, .need_uplink = DPDK_RADIO && wire };
	if (!link_dump(&all)) return isolated_ports(isolated);
	const struct link *radio[3];
	unsigned indices[3] = {0};
	bool live = DPDK_RADIO, complete = true;
	EACH(i, aps) {
		radio[i] = find_link(&all, aps[i]);
		if (!radio[i] || !radio[i]->up) { live = false; continue; }
		indices[i] = radio[i]->index;
		if (!radio[i]->sampled || radio[i]->rx >= SAFE_INT || radio[i]->tx >= SAFE_INT ||
		    radio[i]->rx_packets >= SAFE_INT || radio[i]->tx_packets >= SAFE_INT) complete = false;
	}
	if (!resolved && !live) return isolated_ports(isolated);
	Json *ports = json_object_new_object();
	int selected = live ? radio_role(&s) : -1;
	if (selected >= 0) {
		EACH(i, aps)
			if (radio[i]->master != s.master) selected = -1;
	}
	EACH(i, roles) {
		if (i == 2 && selected != 2) continue;
		const struct role *r = &s.role[i];
		const struct link *p = find_link(&all, r->name);
		if (!p || p->index != r->index) continue;
		Json *row = reading(p, all.stamp, true, false);
		if (!r->up) flag(row, "sample", false);
		if (DPDK_RADIO && i == 1 && r->up && wire) *wire = uplink(&all, p);
		if (selected == (int)i && yes(row, "sample") && forwarding(r, indices)) {
			*wifi = roles[i];
			attach_radios(row, radio, all.stamp, true);
		} else if (i == 2) { json_object_put(row); continue; }
		add(ports, roles[i], row);
	}
	if (live && complete && !*wifi) {
		Json *row = json_object_new_object();
		attach_radios(row, radio, all.stamp, true);
		add(ports, "radios", row);
	}
	if (isolated) lab_ports(ports, &all);
	return ports;
}
#endif
