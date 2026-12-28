// SPDX-License-Identifier: GPL-2.0-only
/* Read-only rpcd endpoints. Mutations, boot and explicit binary inspection
 * continue through the separately installed control program. */
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <endian.h>
#include <glob.h>
#include <openssl/sha.h>
#include <sys/utsname.h>
#include <uci.h>
#include <mtk-read/mtk-status.h>

#define PARAM EIP "/parameters/"
#define POLICY "/var/run/mtk-"

static const char *const tx_modes[] = { "native", "batch", "ktls", "eip", NULL };
static const char *const vision_modes[] = { "off", "rx", "both", NULL };
static const char *const pair_modes[] = {
	"off off", "off rx", "off both", "rx off", "rx rx", "rx both",
	"both off", "both rx", "both both", NULL
};
static const char *const modes[] = { "auto", "cpu", NULL };

static const char *choice(const char *s, const char *const *allowed)
{
	for (; *allowed; allowed++)
		if (eq(s, *allowed)) return *allowed;
	return NULL;
}

static const char *policy(const char *path, const char *const *allowed)
{
	char buf[17];
	if (!read_text(path, buf, sizeof(buf))) return NULL;
	size_t n = strlen(buf);
	if (!n || buf[n-1] != '\n') return NULL;
	buf[n-1] = 0;
	return choice(buf, allowed);
}

/* Import only this committed file. Never merge /tmp/.uci or launch uci show. */
static void saved_preferences(Json *out)
{
	struct stat st;
	struct uci_context *ctx = uci_alloc_context();
	struct uci_package *pkg = NULL;
	struct uci_section *section = NULL;
	int fd = open("/etc/config/eip197", O_RDONLY | O_CLOEXEC | O_NONBLOCK);
	if (fd >= 0) {
		FILE *f = fdopen(fd, "r");
		if (f && ctx && !fstat(fd, &st) && S_ISREG(st.st_mode) &&
		    st.st_size > 0 && st.st_size <= 16384 &&
		    uci_import(ctx, f, "eip197", &pkg, true) == UCI_OK && pkg)
			section = uci_lookup_section(ctx, pkg, "main");
		if (f) fclose(f); else close(fd);
	}
	const char *const names[] = { "mode", "tx_mode", "vision", "mihomo", "xray" };
	const char *const *valid[] = { modes, tx_modes, vision_modes, pair_modes, pair_modes };
	const char *saved[5] = {0};
	if (section) {
		EACH(i, names) {
			struct uci_option *op = uci_lookup_option(ctx, section, names[i]);
			if (!op && i >= 2) saved[i] = valid[i][0];
			else if (op && op->type == UCI_TYPE_STRING)
				saved[i] = choice(op->v.string, valid[i]);
		}
	}
	if (ctx) uci_free_context(ctx);
	Json *prefs = NULL;
	if (saved[0] && saved[1]) {
		prefs = json_object_new_object();
		text(prefs, "mode", saved[0]);
		text(prefs, "tx_mode", saved[1]);
	}
	add(out, "saved", prefs);
	text(out, "vision_saved", saved[2]);
	text(out, "mihomo_saved", saved[3]);
	text(out, "xray_saved", saved[4]);
}

static Json *core_present(void)
{
	DIR *proc = opendir("/proc");
	if (!proc) return NULL;
	bool complete = true, found = false;
	struct dirent *entry;
	unsigned count = 0;
	while ((entry = readdir(proc))) {
		const char *pid = entry->d_name;
		if (pid[strspn(pid, "0123456789")]) continue;
		if (++count > 512) { complete = false; break; }
		char path[sizeof(entry->d_name) + 16], name[129];
		snprintf(path, sizeof(path), "/proc/%s/comm", pid);
		if (!read_text(path, name, sizeof(name)) || !name[0]) complete = false;
		if (eq(name, "sing-box\n") || eq(name, "singbox\n")) { found = true; break; }
	}
	closedir(proc);
	return found || complete ? json_object_new_boolean(found) : NULL;
}

static bool compatible(const char *path, const char *wanted)
{
	char data[513];
	ssize_t n = bounded(path, data, sizeof(data));
	for (ssize_t i = 0; i < n; i += strlen(data + i) + 1)
		if (eq(data + i, wanted)) return true;
	return false;
}

/* Keep only one page and the marker overlap while scanning a disabled driver. */
static bool managed_module(const char *path)
{
	static const char marker[] = "eip_managed=1";
	char page[4096 + sizeof(marker)];
	FILE *f = fopen(path, "re");
	if (!f) return false;
	size_t keep = 0, n;
	bool found = false;
	while ((n = fread(page + keep, 1, 4096, f))) {
		n += keep;
		if (memmem(page, n, marker, sizeof(marker))) { found = true; break; }
		keep = n < sizeof(marker) ? n : sizeof(marker) - 1;
		memmove(page, page + n - keep, keep);
	}
	fclose(f);
	return found;
}

static const char *preflight(void)
{
	if (!compatible("/proc/device-tree/compatible", "mediatek,mt7988a")) return "board";
	glob_t nodes = {0};
	char path[512];
	bool match = !glob("/sys/bus/platform/devices/15600000.*", 0, NULL, &nodes) &&
	             nodes.gl_pathc == 1;
	if (match) {
		snprintf(path, sizeof(path), "%s/of_node/compatible", nodes.gl_pathv[0]);
		match = compatible(path, "security-ip-197-srv");
		snprintf(path, sizeof(path), "%s/driver", nodes.gl_pathv[0]);
	}
	globfree(&nodes);
	if (!match) return "device";
	if (!access(path, F_OK) || directory("/sys/module/crypto_safexcel")) return "occupied";
	if (!directory("/sys/module/mtkhnat")) return "network";
	struct utsname info;
	struct stat st;
	if (uname(&info)) return "module";
	snprintf(path, sizeof(path), "/lib/modules/%s/crypto-eip-inline.ko", info.release);
	if (stat(path, &st) || !S_ISREG(st.st_mode)) return "module";
	if (st.st_size > (16 << 20) || !managed_module(path)) return "legacy";
	return access("/var/run/eip197.load", F_OK) ? "" : "attempt";
}

static Json *app_stats(const char *path, bool paired)
{
	static const char *const groups[] = {"tcp","ws","grpc","vision"};
	static const char *const keys[] = {
		"go_rx","go_tx","kernel_rx","kernel_tx","direct_rx","direct_tx","fail_rx","fail_tx"
	};
	Json *out = json_object_new_object();
	unsigned char data[257];
	if (bounded(path, data, sizeof(data)) != (paired ? 256 : 64)) return out;
	for (unsigned i = 0; i < (paired ? 4u : 1u); i++) {
		Json *stats = paired ? json_object_new_object() : out;
		EACH(j, keys) {
			uint64_t value;
			memcpy(&value, data + 64*i + 8*j, 8);
			digits(stats, keys[j], le64toh(value));
		}
		if (paired) add(out, groups[i], stats);
	}
	return out;
}

static void policies(Json *out)
{
	const char *tx = policy(POLICY "trojan-tx", tx_modes);
	text(out, "tx_mode", tx ? tx : "native");
	flag(out, "policy_valid", tx != NULL);
	const char *const apps[] = {"vision", "mihomo", "xray"};
	EACH(i, apps) {
		char path[64], key[32];
		snprintf(path, sizeof(path), POLICY "%s-mode", apps[i]);
		const char *const *allowed = i ? pair_modes : vision_modes;
		const char *mode = policy(path, allowed);
		snprintf(key, sizeof(key), "%s_mode", apps[i]);
		text(out, key, mode ? mode : allowed[0]);
		snprintf(path, sizeof(path), POLICY "%s-stats", apps[i]);
		snprintf(key, sizeof(key), "%s_stats", apps[i]);
		add(out, key, app_stats(path, i != 0));
	}
}

static void tls_sessions(Json *out)
{
	char data[4097], *p = data, *line;
	if (!read_text("/proc/net/tls_stat", data, sizeof(data))) return;
	const char *const fields[] = { "TlsTxSw", "TlsRxSw" };
	unsigned seen[2] = {0};
	char *valid[2] = {0};
	while ((line = strsep(&p, "\n"))) {
		EACH(i, fields) {
			size_t n = strlen(fields[i]);
			if (strncmp(line, fields[i], n) || isalnum((unsigned char)line[n]) || line[n] == '_')
				continue;
			seen[i]++;
			size_t ws = strspn(line+n, " \t");
			uint64_t value;
			if (ws && decimal(line+n+ws, &value)) valid[i] = line+n+ws;
		}
	}
	EACH(i, fields)
		if (seen[i] == 1 && valid[i]) text(out, i ? "rx_sw" : "tx_sw", valid[i]);
}

/* Match the existing opaque boot/inode identifier. Never publish the boot id. */
static bool epoch(ino_t inode, char out[33])
{
	char boot[65], key[96];
	if (!inode || !read_text("/proc/sys/kernel/random/boot_id", boot, sizeof(boot))) return false;
	size_t len = strcspn(boot, "\n");
	if (len != 36 || (boot[len] && boot[len+1])) return false;
	boot[len] = 0;
	for (unsigned i = 0; i < len; i++)
		if (i == 8 || i == 13 || i == 18 || i == 23 ? boot[i] != '-' :
		    !strchr("0123456789abcdef", boot[i])) return false;
	int n = snprintf(key, sizeof(key), "%s/%" PRIuMAX, boot, (uintmax_t)inode);
	unsigned char hash[SHA256_DIGEST_LENGTH];
	if (n <= 0 || (size_t)n >= sizeof(key) || !SHA256((unsigned char *)key, n, hash)) return false;
	static const char hex[] = "0123456789abcdef";
	for (unsigned i = 0; i < 16; i++) {
		out[2*i] = hex[hash[i] >> 4];
		out[2*i+1] = hex[hash[i] & 15];
	}
	out[32] = 0;
	return true;
}

static void optional(Json *out, const char *path, const char *const *keys, size_t n, bool boolean)
{
	char data[513], *vals[7];
	if (n > COUNT(vals) || !read_text(path, data, sizeof(data)) || !counters(data, vals, n) ||
	    (boolean && !eq(vals[0], "0") && !eq(vals[0], "1"))) return;
	for (size_t i = 0; i < n; i++) text(out, keys[i], vals[i]);
}

static void diagnostics(Json *driver)
{
	const char *const tx[] = {"tls_registered","tls_hw","tls_bytes","tls_cpu","tls_busy"};
	const char *const rx[] = {"tls_rx_registered","tls_rx_hw","tls_rx_bytes","tls_rx_cpu",
	                          "tls_rx_busy","tls_rx_inline","tls_rx_bad"};
	const char *const queue[] = {"dma_timeouts","quarantines","rx_queue_full"};
	const char *const shared[] = {"shared_rx_records","shared_rx_bytes"};
	optional(driver, PARAM "tls_tx_stats", tx, COUNT(tx), true);
	optional(driver, PARAM "tls_rx_stats", rx, COUNT(rx), true);
	optional(driver, PARAM "gcm_queue_stats", queue, COUNT(queue), false);
	if (exact(PARAM "tls_rx_shared", "Y\n"))
		optional(driver, PARAM "tls_rx_shared_stats", shared, COUNT(shared), false);
	inline_counts(driver, true);
}

static bool same_module(ino_t inode)
{
	struct stat st;
	return !stat(EIP, &st) && st.st_ino == inode;
}

static Json *collect(bool rates, bool history)
{
	struct stat st;
	bool loaded = !stat(EIP, &st) && S_ISDIR(st.st_mode);
	Json *out = json_object_new_object();
	if (!rates) {
		flag(out, "ok", true);
		flag(out, "loaded", loaded);
		flag(out, "sa_valid", false);
		flag(out, "af", directory("/sys/module/algif_aead"));
		text(out, "state", loaded ? "unknown" : "idle");
		saved_preferences(out);
		add(out, "core_present", core_present());
		policies(out);
		tls_sessions(out);
	}
	uint64_t sampled = now_ms();
	if (!loaded) {
		if (rates) return out;
		text(out, "block", preflight());
		flag(out, "interrupted", !lstat("/etc/eip197.loading", &st));
		goto done;
	}
	char pref[9], gcm[513], stats[513], id[33], *v[7], *m[6];
	read_text(PARAM "prefer_hw", pref, sizeof(pref));
	read_text(PARAM "gcm_stats", gcm, sizeof(gcm));
	read_text(PARAM "managed_stats", stats, sizeof(stats));
	sampled = now_ms();
	const char *state = gcm_row(gcm, v);
	const char *mode = eq(pref, "Y\n") ? "auto" : eq(pref, "N\n") ? "cpu" : NULL;
	if (!mode || strncmp(stats, "1 ", 2) || !counters(stats+2, m, 6) ||
	    !exact(PARAM "prefer_hw", pref)) mode = NULL;
	if (rates && (!eq(state, "ready") || !mode)) return out;
	/* Only full diagnostics need a separate, discardable snapshot. */
	Json *driver = rates ? out : json_object_new_object();
	if (!rates) diagnostics(driver);
	if (!same_module(st.st_ino) || !epoch(st.st_ino, id)) {
		if (rates) return out;
		json_object_put(driver);
		goto done;
	}
	text(driver, "epoch", id);
	if (state) {
		if (rates) text(driver, "pending", v[6]);
		else {
			const char *const keys[] = {"enc","dec","bytes","bad","faults","rejected","pending"};
			text(driver, "state", state);
			EACH(i, keys) text(driver, keys[i], v[i]);
		}
	}
	if (mode) {
		const char *const keys[] = {"tx","rx","software","fallback","cpu_bad","cpu_errors"};
		text(driver, "mode", mode);
		for (unsigned i = 0; i < (rates ? 2 : COUNT(keys)); i++) text(driver, keys[i], m[i]);
		if (!rates && history) {
			struct target t = { .key.id = st.st_ino, .now = sampled };
			strcpy(t.key.name, mode);
			if (eq(state, "ready")) snapshot(&t, 1, true);
			if (!exact(PARAM "prefer_hw", pref) || !same_module(st.st_ino)) {
				json_object_put(driver);
				json_object_put(out);
				return parse_object("{\"ok\":false,\"error\":\"changed\"}");
			}
			add(driver, "history", series(&t, true));
		}
	}
	if (rates) goto done;
	json_object_object_foreach(driver, key, val) {
		add(out, key, json_object_get(val));
	}
	json_object_put(driver);
done:
	num(out, "sampled", sampled);
	if (!rates) num(out, "sample_age_ms", now_ms() - sampled);
	return out;
}

int main(int argc, char **argv)
{
#ifdef RATES_ONLY
	const bool rates = true;
#else
	const bool rates = false;
#endif
	if (argc == 2 && eq(argv[1], "list") && rates) { puts("{\"read\":{}}"); return 0; }
	if (argc == 3 && eq(argv[1], "call") && eq(argv[2], rates ? "read" : "status")) {
		Json *in = request();
		Json *result = collect(rates, !rates && yes(in, "history"));
		json_object_put(in);
		return reply(result);
	}
	if (!rates) execv("/usr/libexec/luci.eip197-control", argv);
	return 1;
}
