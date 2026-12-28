// SPDX-License-Identifier: GPL-2.0-only
/* Sealed monitor samples and the cumulative hardware ledger only. */
#ifndef DPDK_MONITOR_H
#define DPDK_MONITOR_H
#ifndef SAMPLE
#define SAMPLE "/var/run/dpdk-sample.json"
#define HNAT "/sys/kernel/debug/hnat/"
#define PROBE "/var/run/dpdk-ps.json"
#endif

static bool has(Json *row, const char *k)
{
	Json *v;
	return json_object_is_type(row, json_type_object) && json_object_object_get_ex(row, k, &v);
}

/* -1 is always invalid for a reported count, including a missing count. */
static int64_t count_of(Json *row, const char *k)
{
	Json *v = field(row, k);
	if (!json_object_is_type(v, json_type_int)) return -1;
	int64_t n = json_object_get_int64(v);
	return n < 0 || (uint64_t)n >= SAFE_INT ? -1 : n;
}

static bool valid_sample(Json *stats)
{
	int64_t frames = count_of(stats, "frames"), bytes = count_of(stats, "bytes");
	int64_t ip4 = count_of(stats, "ipv4"), ip6 = count_of(stats, "ipv6");
	int64_t arp = count_of(stats, "arp"), tagged = count_of(stats, "tagged");
	if (frames < 0 || frames > 65536 || bytes < 0 || !!frames != !!bytes ||
	    ip4 < 0 || ip6 < 0 || arp < 0 || ip4+ip6+arp > frames || tagged < 0 || tagged > frames ||
	    count_of(stats, "duration_ms") <= 0 || !json_object_is_type(field(stats, "limited"), json_type_boolean) ||
	    yes(stats, "limited") != (frames == 65536)) return false;
	int64_t npu = count_of(stats, "npu_frames"), cpu = count_of(stats, "cpu_frames");
	if ((has(stats, "npu_frames") && (npu < 0 || npu > frames)) ||
	    (has(stats, "cpu_frames") && (cpu < 0 || npu < 0 || npu+cpu != frames))) return false;
	const char *wait = string(stats, "rx_wait"), *kind = string(stats, "classifier");
	if (has(stats, "rx_wait") && !eq(wait, "socket") && !eq(wait, "timer")) return false;
	if ((field(stats, "classifier") && !eq(kind, "ready") && !eq(kind, "active") &&
	     !eq(kind, "cpu") && !eq(kind, "fallback")) || (eq(kind, "active") && npu <= 0) ||
	    ((eq(kind, "ready") || eq(kind, "cpu")) && npu > 0)) return false;
	if (has(stats, "classifier_reason")) {
		const char *why = string(stats, "classifier_reason");
		bool valid = eq(kind, "cpu") && (eq(why, "load_gate") || eq(why, "unavailable") ||
		             eq(why, "probe_busy") || eq(why, "probe_failed") || eq(why, "expired"));
		valid |= eq(kind, "fallback") && (eq(why, "expired") || eq(why, "batch_failed") ||
		                                 eq(why, "flow_failed"));
		if (!valid) return false;
	}
	if (has(stats, "l2_busy_frames") || has(stats, "l2_deferred_frames")) {
		int64_t busy = count_of(stats, "l2_busy_frames"), deferred = count_of(stats, "l2_deferred_frames");
		if (busy < 0 || deferred < 0 || npu < 0 || busy+deferred+npu > frames) return false;
	}
	int64_t drops = count_of(stats, "socket_drops"), packets = count_of(stats, "socket_packets");
	int64_t trunc = count_of(stats, "truncated"), captured = count_of(stats, "captured_bytes");
	if (has(stats, "socket_drops") && (drops < 0 || drops > UINT32_MAX || (!frames && drops))) return false;
	if (has(stats, "socket_packets") && (drops < 0 || packets < frames+drops || packets > UINT32_MAX)) return false;
	if (has(stats, "truncated") && (trunc < 0 || trunc > frames)) return false;
	if (DPDK_RADIO && has(stats, "captured_bytes") &&
	    (trunc < 0 || captured < 0 || captured > bytes || !!captured != !!frames ||
	     bytes > frames*UINT32_MAX || bytes-captured < trunc || (bytes != captured && !trunc))) return false;
	return true;
}

static bool main_radios(void)
{
	return DPDK_RADIO && directory(NET "ra0") && directory(NET "rai0") && directory(NET "rax0");
}

static bool matches(Json *row, int pid, Json *ports, const char *wifi)
{
	const char *source = string(row, "source");
	bool following = DPDK_RADIO && yes(row, "follow_wifi");
	if (pid <= 0 || count_of(row, "pid") != pid || count_of(row, "time") < 0 ||
	    (!eq(source, "lan") && !eq(source, "wan") && !eq(source, MIRROR) &&
	     !(following && eq(source, "apbridge"))) || !valid_sample(field(row, "stats"))) return false;
	Json *port = field(ports, source);
	if (!yes(port, "sample") || count_of(row, "index") <= 0 ||
	    count_of(row, "index") != count_of(port, "index") ||
	    !eq(string(row, "name"), string(port, "name"))) return false;
	if (!following) return eq(source, MIRROR) || !main_radios();
	Json *indices = field(row, "radio_indices"), *radios = field(port, "wireless");
	if (!eq(wifi, source) || !json_object_is_type(indices, json_type_array) ||
	    !json_object_is_type(radios, json_type_array) ||
	    json_object_array_length(indices) != 3 || json_object_array_length(radios) != 3) return false;
	EACH(i, aps) {
		Json *id = json_object_array_get_idx(indices, i);
		if (!json_object_is_type(id, json_type_int) ||
		    json_object_get_int64(id) != count_of(json_object_array_get_idx(radios, i), "index")) return false;
	}
	return true;
}

/* Hold a single immutable snapshot across interface discovery. Reject stale
 * or mismatched samples before paying for a netifd dump, then recheck age. */
static Json *pending_sample(int pid)
{
	char raw[8193];
	if (pid <= 0 || !read_text(SAMPLE, raw, sizeof(raw))) return NULL;
	Json *row = parse_object(raw);
	int64_t stamp = count_of(row, "time");
	if (stamp >= 0 && count_of(row, "pid") == pid && now_ms() - (uint64_t)stamp < 8000)
		return row;
	json_object_put(row);
	return NULL;
}

static Json *current_sample(Json *row, int pid, Json *ports, const char *wifi)
{
	if (row && ports && matches(row, pid, ports, wifi)) {
		uint64_t age = now_ms() - count_of(row, "time");
		if (age < 8000) {
			num(row, "age_ms", age);
			return row;
		}
	}
	json_object_put(row);
	return NULL;
}

static bool probing(int pid)
{
	if (pid <= 0) return false;
	char path[64];
	snprintf(path, sizeof(path), SAMPLE ".%d", pid);
	int fd = open(path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
	if (fd < 0) return false;
	bool busy = flock(fd, LOCK_SH | LOCK_NB) && errno == EWOULDBLOCK;
	close(fd);
	return busy;
}

static Json *parse_ledger(char *raw)
{
	const char *const keys[] = {"mib_read_bytes", "ct_written_bytes", "poll_active_owned_slots",
		"read_error", "unknown_loss_events", "unowned_bytes", "paused", "quarantine",
		"bridge_bytes", "bridge_active", "bridge_stale", "bridge_nomem"};
	uint64_t rows[3][COUNT(keys)] = {0}, totals[COUNT(keys)] = {0};
	unsigned seen[3] = {0}, ppes = 0, ps = 0, busy = 0, blocked = 0, engines = 0, limit = 8;
	if (strncmp(raw, "experimental_enabled=1\n", sizeof("experimental_enabled=1\n")-1) ||
	    raw[strlen(raw)-1] != '\n') return NULL;
	/* Ledger completeness depends on the kernel, not the Wi-Fi build option. */
	bool modern = strstr(raw, "ipv6_account_engines=") != NULL;
	bool poll = false;
	char *line;
	while ((line = strsep(&raw, "\n"))) {
		if (modern && !strncmp(line, "ipv6_account_engines=", sizeof("ipv6_account_engines=")-1)) {
			char *v = line + sizeof("ipv6_account_engines=")-1;
			if (engines || *v < '1' || *v > '3' || v[1]) return NULL;
			engines = *v - '0';
		}
		if (modern) {
			const char *p = strstr(line, "poll_enabled=");
			if (p && (p == line || isspace((unsigned char)p[-1]))) {
				p += sizeof("poll_enabled=")-1;
				if ((*p == '0' || *p == '1') && (!p[1] || isspace((unsigned char)p[1]))) poll = true;
			}
		}
		char *p = line;
		if (consume(&p, "ps_runtime=1 busy=") && (*p == '0' || *p == '1')) {
			unsigned b = *p++ - '0';
			if (consume(&p, " blocked=") && (*p == '0' || *p == '1') && !p[1]) {
				ps++;
				busy = b;
				blocked = *p - '0';
			}
		}
		if (!consume(&line, "ppe=")) continue;
		if (*line < '0' || *line > '2' || (line[1] && !isspace((unsigned char)line[1]))) return NULL;
		unsigned engine = *line++ - '0';
		ppes |= 1u << engine;
		char *kv;
		while ((kv = strsep(&line, " \t"))) {
			char *key = strsep(&kv, "=");
			EACH(i, keys) {
				if (*key != *keys[i] || !eq(key, keys[i])) continue;
				uint64_t value;
				if ((seen[engine] & (1u << i)) || !kv || !decimal(kv, &value) ||
				    value >= SAFE_INT || totals[i]+value >= SAFE_INT) return NULL;
				if (i == 8) limit = COUNT(keys);
				seen[engine] |= 1u << i;
				rows[engine][i] = value;
				totals[i] += value;
				break;
			}
		}
	}
	if (!ppes || (modern && (!poll || ppes != (1u << engines)-1))) return NULL;
	EACH(i, rows) {
		if (!(ppes & (1u << i))) continue;
		if (seen[i] != (1u << limit)-1 ||
		    rows[i][1]+rows[i][5]+rows[i][8] > rows[i][0]) return NULL;
	}
	Json *out = json_object_new_object();
	for (unsigned i = 0; i < limit; i++) num(out, keys[i], totals[i]);
	if (ps == 1) {
		num(out, "ps_runtime", 1);
		num(out, "ps_busy", busy);
		num(out, "ps_blocked", blocked);
	}
	return out;
}

static Json *ppe_snapshot(void)
{
	char raw[32769];
	if (!read_text(HNAT "accounting", raw, sizeof(raw))) return NULL;
	for (unsigned char *p = (unsigned char *)raw; *p; p++)
		if (*p > 127) return NULL;
	return parse_ledger(raw);
}

static const char *gate(Json *row, Json *hw, const char *session)
{
	const char *source = string(row, "source");
	if (!eq(source, "lan") && !eq(source, "wan")) return "off";
	if (count_of(hw, "ps_runtime") != 1 || !session || !*session) return "unsupported";
	if (count_of(hw, "ps_blocked") || count_of(hw, "paused") || count_of(hw, "quarantine")) return "blocked";
	if (count_of(hw, "ps_busy")) return "busy";
	Json *stats = field(row, "stats");
	const char *kind = string(stats, "classifier"), *observer = string(stats, "rx_observer");
	int64_t usage = count_of(stats, "npu_milli");
	if (yes(stats, "reduced") || usage < 0 || usage >= 95000 || count_of(row, "age_ms") >= 5000 ||
	    (!eq(kind, "active") && !eq(kind, "ready")) || (!eq(observer, "idle") && !eq(observer, "sampled")) ||
	    !has(field(stats, "tdma_rx"), "generation")) return "waiting";
	return "ready";
}

static Json *probe_status(Json *row, Json *hw)
{
	const char *session = string(field(row, "stats"), "ps_session");
	const char *state = gate(row, hw, session);
	char raw[4097];
	Json *last = NULL;
	if (session && *session && read_text(PROBE, raw, sizeof(raw))) {
		Json *job = parse_object(raw);
		const char *phase = string(job, "state");
		int64_t stamp = count_of(job, "stamp");
		uint64_t age = now_ms() - stamp;
		if (eq(session, string(job, "session")) && phase && stamp >= 0 && age < 60000) {
			if (eq(phase, "queued") && age >= 7000) text(job, "state", "expired");
			else if (eq(phase, "running") && age >= 13000) text(job, "state", "unknown");
			else if (eq(phase, "queued") || eq(phase, "running")) state = "busy";
			/* Never include local-only observations, packet data or receipt identifiers. */
			if (!json_object_get_boolean(field(job, "unicast")) && !has(job, "asm_source")) {
				const char *const private[] = {"token","selection","window","request_id","arm_id",
				                               "rx_witness","rx_train","ring_read_ms"};
				if (has(job, "token")) flag(job, "train", true);
				EACH(i, private) json_object_object_del(job, private[i]);
				last = json_object_get(job);
			}
		}
		json_object_put(job);
	}
	Json *out = json_object_new_object();
	text(out, "gate", state);
	add(out, "last", last);
	return out;
}
#endif
