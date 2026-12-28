// SPDX-License-Identifier: GPL-2.0-only
/* Native rpcd status and rates. Policy, sampling and explicit diagnostics
 * retain their existing control path and lock discipline. */
#define _GNU_SOURCE
#include <sys/ioctl.h>
#include <sys/sysmacros.h>
#include <mtk-read/mtk-status.h>
#include "network.h"
#include "monitor.h"

struct service_state {
	bool valid, lab, monitor;
	int pid;
};

static void on_service(struct ubus_request *req, int type, struct blob_attr *msg)
{
	static const struct blobmsg_policy service[] = {
		{ "dpdk", BLOBMSG_TYPE_TABLE }, { "error", BLOBMSG_TYPE_UNSPEC }
	};
	static const struct blobmsg_policy inst = { "instances", BLOBMSG_TYPE_TABLE };
	static const struct blobmsg_policy attrs[] = {
		{ "running", BLOBMSG_TYPE_BOOL }, { "pid", BLOBMSG_TYPE_INT32 }
	};
	(void)type;
	struct service_state *s = req->priv;
	struct blob_attr *top[2], *list = NULL, *item;
	size_t rem;
	if (!msg || blobmsg_parse(service, 2, top, blob_data(msg), blob_len(msg)) || top[1]) return;
	if (!top[0]) { s->valid = !blob_len(msg); return; }
	if (blobmsg_parse(&inst, 1, &list, blobmsg_data(top[0]), blobmsg_data_len(top[0]))) return;
	if (!list) { s->valid = true; return; }
	blobmsg_for_each_attr(item, list, rem) {
		struct blob_attr *tb[2];
		if (blobmsg_type(item) != BLOBMSG_TYPE_TABLE ||
		    blobmsg_parse(attrs, 2, tb, blobmsg_data(item), blobmsg_data_len(item)) || !tb[0]) return;
		const char *name = blobmsg_name(item);
		if (eq(name, "lab")) s->lab = blobmsg_get_bool(tb[0]);
		else if (eq(name, "monitor")) {
			s->monitor = blobmsg_get_bool(tb[0]);
			s->pid = tb[1] ? (int)blobmsg_get_u32(tb[1]) : 0;
		} else if (!eq(name, "restore")) return;
	}
	s->valid = !rem;
}

static bool service(struct ubus_context *bus, struct service_state *state)
{
	if (!bus) return false;
	struct blob_buf b = {0};
	uint32_t id;
	blob_buf_init(&b, 0);
	bool ok = b.head && !blobmsg_add_string(&b, "name", "dpdk") &&
	          !ubus_lookup_id(bus, "service", &id) &&
	          !ubus_invoke(bus, id, "list", b.head, on_service, state, 1000) && state->valid;
	blob_buf_free(&b);
	return ok;
}

static Json *passwall(void)
{
	char buf[32];
	uint64_t values[2];
	const char *const paths[] = { HNAT "passwall", HNAT "passwall_retired" };
	EACH(i, paths) {
		if (!read_text(paths[i], buf, sizeof(buf))) return NULL;
		size_t len = strlen(buf);
		if (len && buf[len-1] == '\n') buf[len-1] = 0;
		if (!decimal(buf, &values[i]) || values[i] > UINT32_MAX) return NULL;
	}
	Json *result = json_object_new_object();
	text(result, "mode", values[0] == UINT32_MAX ? "hold" : values[0] ? "guard" : "off");
	num(result, "retired", values[1]);
	return result;
}

static Json *eip_status(void)
{
	Json *out = json_object_new_object();
	bool loaded = directory(EIP);
	flag(out, "loaded", loaded);
	flag(out, "af_alg", directory("/sys/module/algif_aead"));
	flag(out, "sa_valid", false);
	if (!loaded) return out;
	inline_counts(out, false);
	char data[257], *v[7];
	if (!read_text(EIP "/parameters/gcm_stats", data, sizeof(data))) return out;
	const char *state = gcm_row(data, v);
	if (!state) return out;
	const char *const keys[] = {"enc","dec","bytes","bad_tag","faults","rejected","pending"};
	EACH(i, keys) if (strlen(v[i]) > 19) return out;
	text(out, "state", state);
	EACH(i, keys) num(out, keys[i], strtoull(v[i], NULL, 10));
	return out;
}

/* Fixed read-only availability query in dpdk/app/filter.c. Never touch a
 * UIO queue or expose command selection, filter marks or MAC addresses. */
static const char *npu_state(void)
{
	struct stat st;
	if (stat("/dev/npu-dpdk", &st) || !S_ISCHR(st.st_mode)) return "absent";
	struct availability { uint32_t type, kind; uint8_t available, reserved[11]; };
	_Static_assert(sizeof(struct availability) == 20, "NPU query ABI");
	struct availability query = {.kind = 1};
	int fd = open("/dev/npu-dpdk", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
	if (fd < 0) return "error";
	int rc = ioctl(fd, _IOWR('N', 4, struct availability), &query);
	close(fd);
	return rc ? "error" : query.available ? "available" : "full";
}

static bool lab_devices(bool *dma)
{
	DIR *d = opendir("/sys/class/uio");
	if (!d) return false;
	struct dirent *entry;
	unsigned found = 0;
	while ((entry = readdir(d))) {
		const char *id = entry->d_name;
		if (strncmp(id, "uio", 3) || !id[3] || id[3 + strspn(id+3, "0123456789")]) continue;
		char path[sizeof(entry->d_name) + 32], name[64], expected[64];
		snprintf(path, sizeof(path), "/sys/class/uio/%s/name", id);
		if (!read_text(path, name, sizeof(name))) continue;
		if (eq(name, "mt7988-dma-v1\n") || eq(name, "r4-mt7988-dma-v1\n")) *dma = true;
		if (!eq(name, "dpdk-lab0\n") && !eq(name, "dpdk-lab1\n")) continue;
		snprintf(path, sizeof(path), "/sys/class/uio/%s/version", id);
		if (!exact(path, "2\n")) continue;
		struct stat node;
		snprintf(path, sizeof(path), "/dev/%s", id);
		if (lstat(path, &node) || !S_ISCHR(node.st_mode)) continue;
		snprintf(path, sizeof(path), "/sys/class/uio/%s/dev", id);
		snprintf(expected, sizeof(expected), "%u:%u\n", (unsigned)major(node.st_rdev), (unsigned)minor(node.st_rdev));
		if (exact(path, expected)) found |= eq(name, "dpdk-lab0\n") ? 1 : 2;
	}
	closedir(d);
	return found == 3;
}

static void hardware(Json *out, bool conflict)
{
	bool dma = false;
	bool reserved = !access("/sys/firmware/devicetree/base/soc/ethernet@15100000/mediatek,exclusive-dpdk", F_OK);
	flag(out, "dma_reserved", reserved);
	flag(out, "uio", lab_devices(&dma));
	flag(out, "dma_registered", dma);
	flag(out, "engine", !access("/usr/sbin/dpdk", X_OK));
	text(out, "npu", npu_state());
	bool hnat = false;
	Json *blocks = json_object_new_array();
	if (access("/sys/module", R_OK|X_OK)) json_object_array_add(blocks, json_object_new_string("sysfs"));
	else {
		hnat = directory("/sys/module/mtkhnat") || directory("/sys/module/mtk_hnat");
		if (hnat) json_object_array_add(blocks, json_object_new_string("HNAT"));
		const char *const warp[] = {"warp","whnat","mtk_warp","mt_wifi","mt_wifi7","mtk_hwifi","mtk_wed","en_npu"};
		EACH(i, warp) {
			char path[64];
			snprintf(path, sizeof(path), "/sys/module/%s", warp[i]);
			if (!directory(path)) continue;
			json_object_array_add(blocks, json_object_new_string("WHNAT / WARP"));
			break;
		}
		if (directory("/sys/module/npu") || directory("/sys/module/mtk_npu") ||
		    directory("/sys/module/mtk_wdma_copy") || !access("/dev/npu-dpdk", F_OK))
			json_object_array_add(blocks, json_object_new_string("NPU"));
	}
	if (dma || reserved) json_object_array_add(blocks, json_object_new_string("DMA"));
	if (conflict) json_object_array_add(blocks, json_object_new_string("UIO"));
	add(out, "conflicts", blocks);
	flag(out, "hnat", hnat);
	add(out, "passwall", passwall());
	add(out, "eip", eip_status());
}

static const char *saved_source(void)
{
	char value[6];
	if (!read_text("/etc/dpdk-monitor", value, sizeof(value))) return NULL;
	if (eq(value, "lan\n")) return "lan";
	if (eq(value, "wan\n")) return "wan";
	return DPDK_RADIO && eq(value, "wifi\n") ? "wifi" : NULL;
}

static Json *history(Json *ports, Json *wire, uint64_t sampled)
{
	const char *const names[] = {"lan", "wan", "uplink", "dpdklab0", "dpdklab1", MIRROR};
	struct target targets[COUNT(names)] = {0};
	unsigned n = 0;
	EACH(i, names) {
		Json *p = i == 2 ? wire : field(ports, names[i]);
		const char *name = string(p, "name");
		struct stat st;
		int64_t index = count_of(p, "index"), stamp = count_of(p, "sampled");
		if (!yes(p, "up") || index <= 0 || !valid_name(name) ||
		    stat(i < 3 ? "/proc/self/ns/net" : LAB, &st)) continue;
		struct target *t = &targets[n++];
		t->role = names[i];
		t->key.id = index;
		t->key.ns = st.st_ino;
		strcpy(t->key.name, name);
		t->now = stamp > 0 ? (uint64_t)stamp : sampled;
	}
	Json *out = json_object_new_object();
	if (n) snapshot(targets, n, false);
	for (unsigned i = 0; i < n; i++)
		if (targets[i].count) add(out, targets[i].role, series(targets+i, false));
	return out;
}

static Json *status(bool brief, bool include_history)
{
	Json *out = json_object_new_object();
	struct ubus_context *bus = ubus_connect(NULL);
	struct service_state state = {0};
	bool ok = service(bus, &state);
	flag(out, "ok", ok);
	if (!ok) {
		if (bus) ubus_free(bus);
		return out;
	}
	const char *mode = state.monitor ? (state.lab ? "conflict" : "monitor") :
	                   state.lab ? "isolated" : "normal";
	bool monitor = eq(mode, "monitor"), busy = monitor && probing(state.pid);
	Json *pending = monitor && !(brief && busy) ? pending_sample(state.pid) : NULL;
	if (brief && !pending) {
		ubus_free(bus);
		flag(out, "monitoring", monitor);
		if (busy) flag(out, "probing", true);
		return out;
	}
	bool isolated = !access(LAB, F_OK);
	const char *wifi = NULL;
	bool mirror_only = brief && eq(string(pending, "source"), MIRROR);
	Json *wire = NULL, *ports = mirror_only ? isolated_ports(isolated) :
	                           port_status(bus, isolated, brief ? NULL : &wire, &wifi);
	ubus_free(bus);
	uint64_t sampled = now_ms();
	Json *record = current_sample(pending, state.pid, ports, wifi);
	const char *source = string(record, "source");
	if (brief) {
		if (record) {
			const char *const fields[] = {"name","source","stats","age_ms"};
			EACH(i, fields) add(out, fields[i], json_object_get(field(record, fields[i])));
			add(out, "ppe", eq(source, "apbridge") ? NULL : ppe_snapshot());
		} else flag(out, "monitoring", true);
		json_object_put(record);
		json_object_put(ports);
		return out;
	}
	bool active = exact("/sys/module/dpdk_uio/parameters/pair_active", "Y\n");
	bool conflict = active && !eq(mode, "isolated");
	if (conflict) mode = "conflict";
	bool system_mode = eq(mode, "normal") || eq(mode, "monitor");
	const char *saved = saved_source();
	bool follow = DPDK_RADIO && system_mode &&
	              (yes(record, "follow_wifi") || eq(saved, "wifi") || main_radios());
	if (DPDK_RADIO) {
		const char *const order[] = {record ? source : eq(mode, "isolated") ? "dpdklab0" : "lan",
		                             "wan","apbridge","radios"};
		EACH(i, order) {
			int64_t stamp = count_of(field(ports, order[i]), "sampled");
			if (stamp > 0) { sampled = stamp; break; }
		}
		flag(out, "wifi_auto", follow);
		text(out, "wifi_source", follow ? wifi : NULL);
		num(out, "radio_schema", 1);
		if (!system_mode) { json_object_put(wire); wire = NULL; }
		add(out, "uplink", wire);
	}
	bool ledger = DPDK_RADIO ? system_mode && (!follow || eq(wifi, "lan") || eq(wifi, "wan")) : !!record;
	Json *ppe = ledger ? ppe_snapshot() : NULL;
	add(out, "ppe", ppe);
	add(out, "probe", probe_status(record, ppe));
	flag(out, "probing", busy && eq(mode, "monitor"));
	add(out, "monitor", record);
	add(out, "npu_milli", json_object_get(field(field(record, "stats"), "npu_milli")));
	add(out, "ports", ports);
	text(out, "mode", mode);
	text(out, "saved_source", saved);
	flag(out, "pair_active", active);
	flag(out, "isolated", isolated);
	flag(out, "running", !system_mode);
	num(out, "sampled", sampled);
	hardware(out, conflict);
	if (include_history) add(out, "history", history(ports, wire, sampled));
	return out;
}

int main(int argc, char **argv)
{
#ifdef RATES_ONLY
	const bool rates = true;
#else
	const bool rates = false;
#endif
	if (rates && argc == 2 && eq(argv[1], "list")) {
		puts(DPDK_RADIO ? "{\"read\":{\"source\":\"\",\"uplink\":0,\"wireless\":false}}" :
		                  "{\"read\":{\"source\":\"\"}}");
		return 0;
	}
	if (argc == 3 && eq(argv[1], "call")) {
		bool brief = eq(argv[2], "snapshot");
		if (rates && eq(argv[2], "read")) {
			Json *in = request(), *result = rates_read(in);
			json_object_put(in);
			return reply(result);
		}
		if (!rates && (brief || eq(argv[2], "status"))) {
			Json *in = request();
			bool valid = in && (!json_object_object_length(in) ||
			            (!brief && json_object_object_length(in)==1 &&
			             json_object_is_type(field(in, "history"), json_type_boolean)));
			Json *result = valid ? status(brief, yes(in, "history")) : parse_object("{\"ok\":false}");
			json_object_put(in);
			return reply(result);
		}
	}
	if (!rates) execv("/usr/libexec/luci.dpdk-control", argv);
	return 1;
}
