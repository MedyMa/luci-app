// SPDX-License-Identifier: Apache-2.0
/* Only the procd collector may read hardware. The RPC reads its RAM cache. */
#define _GNU_SOURCE
#include "acceleration.h"
#include "cache.h"
#include <ctype.h>
#include <inttypes.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/wait.h>
#include <time.h>

#define DIR_PATH "/tmp/router-status/"
#define STATS "/sys/kernel/debug/hnat/hnat_stats"
#define USAGE "/usr/bin/mtk-npu-usage"
#define DISPLAY "/usr/bin/mtk-tops-display"
#define PPE_DISPLAY "/usr/bin/mtk-ppe-summary"
#define LEN(a) (sizeof(a) / sizeof((a)[0]))

enum source { PPE, NPU };
static sigset_t events;
static bool stopping;
static pid_t pending[2];

static int64_t ticks(void)
{
	struct timespec ts;
	if (clock_gettime(CLOCK_MONOTONIC, &ts)) {
		stopping = true;
		return 0;
	}
	return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* Signals stay blocked between checking waitpid and sleeping. No handler
 * touches heap, file descriptors or locks. Return early for an exited probe. */
static bool wait_event(int64_t until)
{
	for (;;) {
		int64_t left = until - ticks();
		if (left <= 0)
			return false;
		struct timespec timeout = { left / 1000, left % 1000 * 1000000 };
		int sig = sigtimedwait(&events, NULL, &timeout);
		if (sig == SIGCHLD)
			return true;
		if (sig < 0 && errno == EINTR)
			continue;
		if (sig >= 0 || errno != EAGAIN)
			stopping = true;
		return false;
	}
}

static bool reaped(enum source id, int *status)
{
	if (!pending[id])
		return true;
	pid_t rc = waitpid(pending[id], status, WNOHANG);
	if (rc > 0 || (rc < 0 && errno == ECHILD))
		pending[id] = 0;
	return !pending[id];
}

static bool reap_all(void)
{
	/* SIGCHLD may have coalesced while the other provider was running. */
	bool done = reaped(PPE, NULL);
	return reaped(NPU, NULL) && done;
}

static void probe(enum source id, int out, pid_t parent)
{
	if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0L, 0L, 0L) || getppid() != parent ||
	    sigprocmask(SIG_UNBLOCK, &events, NULL))
		_exit(1);
	if (id == NPU || !access(PPE_DISPLAY, X_OK)) {
		if (dup2(out, STDOUT_FILENO) < 0 ||
		    (out == STDOUT_FILENO && fcntl(out, F_SETFD, 0) < 0))
			_exit(1);
		if (id == PPE)
			execl(PPE_DISPLAY, PPE_DISPLAY, (char *)NULL);
		else if (!access(DISPLAY, X_OK))
			execl(USAGE, USAGE, "--display", (char *)NULL);
		else
			execl(USAGE, USAGE, (char *)NULL);
		_exit(1);
	}
	char raw[2049];
	int fd = open(STATS, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		_exit(1);
	size_t n = 0;
	while (n < sizeof(raw)) {
		ssize_t got = read(fd, raw + n, sizeof(raw) - n);
		if (!got)
			break;
		if (got < 0)
			_exit(1);
		n += got;
	}
	close(fd);
	_exit(!n || n == sizeof(raw) || write(out, raw, n) != (ssize_t)n);
}

/* Both providers are single processes whose valid output fits in one Linux
 * pipe page. Wait for exit before accepting data. A timed-out process stuck
 * in kernel I/O retains its slot and cannot accumulate more probes. */
static size_t capture(enum source id, char *buf, size_t size)
{
	int fds[2], status = -1;
	if (stopping || !reaped(id, NULL) || pipe2(fds, O_CLOEXEC | O_NONBLOCK))
		return 0;
	pid_t parent = getpid();
	int64_t until = ticks() + (id == PPE ? 2000 : 3000);
	pid_t pid = fork();
	if (!pid) {
		close(fds[0]);
		probe(id, fds[1], parent);
		_exit(1);
	}
	close(fds[1]);
	ssize_t n = 0;
	if (pid > 0) {
		pending[id] = pid;
		while (!reaped(id, &status)) {
			if (!wait_event(until)) {
				kill(pid, SIGKILL);
				break;
			}
		}
		if (!pending[id] && status == 0 && !stopping)
			n = read(fds[0], buf, size);
	}
	close(fds[0]);
	if (n <= 0 || (size_t)n >= size || memchr(buf, 0, n))
		return 0;
	buf[n] = 0;
	return n;
}

struct sample {
	int64_t uptime, epoch;
	unsigned engines, capacity, bound, ipv4, ipv6, other;
	bool ppe, wed, loaded;
};

static bool ppe_summary(struct sample *s)
{
	char buf[2049], *p = buf;
	if (access(STATS, R_OK) || !capture(PPE, buf, sizeof(buf)))
		return false;
	enum { AVAILABLE, ALL, BIND, IPv4, IPv6, OTHER, FIELDS };
	const char *names[] = { "AVAILABLE", "ALL", "BIND", "IPV4", "IPV6", "OTHER" };
	unsigned rows[3][FIELDS] = {0}, mask[3] = {0}, version = 0;
	char *keys[128];
	size_t count = 0;
	while (p && *p) {
		char *value = strsep(&p, "\n"), *key = strsep(&value, "=");
		if (!*key || !value || !*value || strlen(value) > 9 ||
		    value[strspn(value, "0123456789")] || count >= LEN(keys))
			return false;
		for (size_t j = 0; j < count; j++)
			if (!strcmp(key, keys[j]))
				return false;
		keys[count++] = key;
		unsigned v = strtoul(value, NULL, 10);
		if (!strcmp(key, "STATS_VERSION"))
			version = v;
		else if (!strcmp(key, "PPE_NUM"))
			s->engines = v;
		else {
			char *suffix = strstr(key, "_PPE");
			if (!suffix)
				continue;
			if (suffix[4] < '0' || suffix[4] > '2' || suffix[5])
				return false;
			unsigned i = suffix[4] - '0';
			for (unsigned j = 0; j < FIELDS; j++) {
				size_t len = strlen(names[j]);
				if (len != (size_t)(suffix - key) || strncmp(key, names[j], len))
					continue;
				if (v > 65536)
					return false;
				rows[i][j] = v;
				mask[i] |= 1U << j;
			}
		}
	}
	if (version != 2 || !s->engines || s->engines > LEN(rows))
		return false;
	for (unsigned i = 0; i < LEN(rows); i++) {
		unsigned *r = rows[i];
		if (i >= s->engines) {
			if (mask[i]) return false;
			continue;
		}
		if (mask[i] != (1U << FIELDS) - 1 || r[AVAILABLE] != 1 || !r[ALL] ||
		    r[BIND] > r[ALL] || r[BIND] != r[IPv4] + r[IPv6] + r[OTHER])
			return false;
		s->capacity += r[ALL];
		s->bound += r[BIND];
		s->ipv4 += r[IPv4];
		s->ipv6 += r[IPv6];
		s->other += r[OTHER];
	}
	return true;
}

static bool string_is(struct json_object *obj, const char *key, const char *value)
{
	struct json_object *v;
	return json_object_object_get_ex(obj, key, &v) && json_object_is_type(v, json_type_string) &&
	       (size_t)json_object_get_string_len(v) == strlen(value) &&
	       !strcmp(json_object_get_string(v), value);
}

static bool cores_match(struct json_object *obj, int64_t mean)
{
	static const char *const names[] = { "Core0", "Core1", "Core2", "Core3", "CoreM" };
	struct json_object *cores, *item;
	int64_t total = 0;
	if (!json_object_object_get_ex(obj, "cores", &cores))
		return true; /* Legacy mean-only provider. */
	if (!json_object_is_type(cores, json_type_object) || json_object_object_length(cores) != 5)
		return false;
	for (size_t i = 0; i < LEN(names); i++) {
		if (!json_object_object_get_ex(cores, names[i], &item) || !json_object_is_type(item, json_type_int))
			return false;
		int64_t value = json_object_get_int64(item);
		if (value < 0 || value > 100000)
			return false;
		total += value;
	}
	return mean == (total && total < 5 ? 1 : total / 5);
}

static int parse_usage(const char *buf, size_t n, const char **unavailable)
{
	struct json_object *obj = parse_snapshot(buf, n), *v;
	int percent = -1;
	if (obj && json_object_is_type(obj, json_type_object) &&
	    json_object_object_get_ex(obj, "schema", &v) &&
	    json_object_is_type(v, json_type_int) && json_object_get_int64(v) == 1 &&
	    json_object_object_get_ex(obj, "available", &v) &&
	    json_object_is_type(v, json_type_boolean) &&
	    string_is(obj, "unit", "mean_core_busy_percent")) {
		if (!json_object_get_boolean(v)) {
			static const char *const known[] = {
				"missing", "no_timeout_tool", "read_failed", "oversized", "invalid", "driver_unsupported"
			};
			if (unavailable)
				for (size_t i = 0; i < LEN(known); i++)
					if (string_is(obj, "coverage", known[i]))
						*unavailable = known[i];
		} else if (string_is(obj, "coverage", "complete") &&
		           json_object_object_get_ex(obj, "core_count", &v) &&
		           json_object_is_type(v, json_type_int) && json_object_get_int64(v) == 5 &&
		           json_object_object_get_ex(obj, "percent_milli", &v) && json_object_is_type(v, json_type_int)) {
			int64_t value = json_object_get_int64(v);
			if (value >= 0 && value <= 100000 && cores_match(obj, value))
				percent = (int)value;
		}
	}
	if (obj)
		json_object_put(obj);
	return percent;
}

static int npu_usage(void)
{
	char buf[1025];
	if (access(USAGE, X_OK))
		return -1;
	size_t n = capture(NPU, buf, sizeof(buf));
	return n ? parse_usage(buf, n, NULL) : -1;
}

/* Project the same checked sample for the standalone RPC. Only approved
 * reason literals and the mean belong in this response. */
int usage_reply(const char *buf, size_t n)
{
	const char *reason = NULL;
	int percent = n ? parse_usage(buf, n, &reason) : -1;
	if (percent >= 0)
		printf("{\"schema\":1,\"available\":true,\"unit\":\"mean_core_busy_percent\","
		       "\"percent_milli\":%d,\"core_count\":5,\"coverage\":\"complete\"}\n", percent);
	else if (reason)
		printf("{\"schema\":1,\"available\":false,\"unit\":\"mean_core_busy_percent\","
		       "\"coverage\":\"%s\"}\n", reason);
	else
		puts("{\"available\":false,\"coverage\":\"provider_invalid\"}");
	return ferror(stdout) != 0;
}

static const char *boolean(bool flag)
{
	return flag ? "true" : "false";
}

static bool publish(const struct sample *s, int percent)
{
	char tmp[] = DIR_PATH "acceleration.XXXXXX";
	char ppe[160] = "", npu[64] = "";
	if (stopping)
		return false;
	if (s->ppe)
		snprintf(ppe, sizeof(ppe), ",\"engines\":%u,\"capacity\":%u,\"bound\":%u,"
			 "\"ipv4\":%u,\"ipv6\":%u,\"other\":%u", s->engines, s->capacity,
			 s->bound, s->ipv4, s->ipv6, s->other);
	if (percent >= 0)
		snprintf(npu, sizeof(npu), ",\"percent_milli\":%d,\"core_count\":5", percent);
	int fd = mkstemp(tmp);
	if (fd < 0)
		return false;
	bool ok = dprintf(fd, "{\"schema\":1,\"available\":true,\"sampled_uptime\":%"PRId64","
			  "\"sampled_at\":\"%"PRId64"\",\"interval\":5,"
			  "\"ppe\":{\"available\":%s,\"unit\":\"bound_table_entries\"%s},"
			  "\"wed\":{\"module_loaded\":%s},"
			  "\"npu\":{\"module_loaded\":%s,\"available\":%s%s}}\n",
			  s->uptime, s->epoch, boolean(s->ppe), ppe, boolean(s->wed),
			  boolean(s->loaded), boolean(percent >= 0), npu) > 0;
	if (!close(fd) && ok && !rename(tmp, DIR_PATH "acceleration.json"))
		return true;
	unlink(tmp);
	return false;
}

static bool module(const char *path)
{
	struct stat st;
	return !stat(path, &st) && S_ISDIR(st.st_mode);
}

static void sample_once(void)
{
	struct sample s = {0};
	struct timespec now;
	s.ppe = ppe_summary(&s);
	s.loaded = module("/sys/module/npu");
	s.wed = module("/sys/module/mtk_warp") || module("/sys/module/mtk_wed");
	if (clock_gettime(CLOCK_BOOTTIME, &now))
		return;
	s.uptime = now.tv_sec;
	s.epoch = time(NULL);
	if (publish(&s, -1) && s.loaded) {
		int percent = npu_usage();
		if (percent >= 0)
			publish(&s, percent);
	}
}

static bool watched(void)
{
	struct timespec now;
	char buf[11];
	FILE *fp = cache_open(DIR_PATH "acceleration.watch", 11);
	if (!fp)
		return false;
	bool valid = text_line(fp, buf, sizeof(buf)) == 1 && *buf &&
		     !buf[strspn(buf, "0123456789")] && getc(fp) == EOF && !ferror(fp);
	fclose(fp);
	if (!valid || clock_gettime(CLOCK_BOOTTIME, &now))
		return false;
	int64_t age = (int64_t)now.tv_sec - strtoll(buf, NULL, 10);
	return age >= 0 && age <= 60;
}

int acceleration_collect(void)
{
	umask(077);
	sigemptyset(&events);
	sigaddset(&events, SIGCHLD);
	sigaddset(&events, SIGTERM);
	sigaddset(&events, SIGINT);
	if (sigprocmask(SIG_BLOCK, &events, NULL) || signal(SIGCHLD, SIG_DFL) == SIG_ERR ||
	    signal(SIGTERM, SIG_DFL) == SIG_ERR || signal(SIGINT, SIG_DFL) == SIG_ERR)
		return 1;
	while (!stopping) {
		bool active = watched();
		if (active)
			sample_once();
		int64_t until = ticks() + (active ? 5000 : 2000);
		do {
			reap_all();
		} while (!stopping && wait_event(until));
	}
	/* A driver may still be unwinding a killed probe. Never wait indefinitely. */
	int64_t until = ticks() + 1000;
	while (!reap_all() && wait_event(until)) {}
	reap_all();
	return 0;
}
