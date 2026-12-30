// SPDX-License-Identifier: Apache-2.0
// Shared by the watched collector and the first reader after an idle period.
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <json-c/json.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define LIMIT 131072
#define TTL_MS 15000
static char buf[LIMIT + 1];
typedef struct json_object Json;

static int64_t clock_ms(void)
{
	struct timespec ts;
	if (clock_gettime(CLOCK_MONOTONIC, &ts))
		return -1;
	return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

/* Match the watch clock's decimal truncation, including times over 2^32 ms. */
static int64_t uptime_ms(void)
{
	const char *path = getenv("TRAFFIC_PROC_UPTIME");
	/* Linux /proc/uptime reports CLOCK_BOOTTIME truncated to hundredths.
	 * Preserve that precision and the fixture override without opening procfs
	 * twice on every fresh RPC cache hit. */
	struct timespec ts;
	if (!path && !clock_gettime(CLOCK_BOOTTIME, &ts))
		return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 10000000 * 10;
	char raw[65];
	int fd = open(path ? path : "/proc/uptime", O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return -1;
	ssize_t n = read(fd, raw, sizeof(raw) - 1);
	close(fd);
	if (n <= 0 || memchr(raw, '\0', (size_t)n))
		return -1;
	raw[n] = 0;
	const char *s = raw;
	while (isspace((unsigned char)*s))
		s++;
	const char *p = s;
	int64_t sec = 0, frac = 0;
	for (; isdigit((unsigned char)*p); p++) {
		if (p - s >= 12 || (p != s && *s == '0'))
			return -1;
		sec = sec * 10 + (*p - '0');
	}
	if (p == s)
		return -1;
	if (*p == '.') {
		int scale = 100;
		p++;
		if (!isdigit((unsigned char)*p))
			return -1;
		while (isdigit((unsigned char)*p)) {
			frac += (*p++ - '0') * scale;
			scale /= 10;
		}
	}
	return !*p || isspace((unsigned char)*p) ? sec * 1000 + frac : -1;
}

static bool has(Json *obj, const char *key)
{
	Json *value;
	return json_object_object_get_ex(obj, key, &value);
}

static bool finite_tree(Json *obj)
{
	switch (json_object_get_type(obj)) {
	case json_type_double:
		return isfinite(json_object_get_double(obj));
	case json_type_array:
		for (size_t i = 0; i < json_object_array_length(obj); i++)
			if (!finite_tree(json_object_array_get_idx(obj, i)))
				return false;
		break;
	case json_type_object: {
		json_object_object_foreach(obj, key, value) {
			(void)key;
			if (!finite_tree(value))
				return false;
		}
		break;
	}
	default:
		break;
	}
	return true;
}

static Json *decode(size_t len)
{
	if (!len || len > LIMIT || memchr(buf, 0, len))
		return NULL;
	buf[len] = 0;
	struct json_tokener *tok = json_tokener_new_ex(32);
	if (!tok)
		return NULL;
	json_tokener_set_flags(tok, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
	Json *obj = json_tokener_parse_ex(tok, buf, (int)len + 1);
	bool ok = json_tokener_get_error(tok) == json_tokener_success;
	json_tokener_free(tok);
	if (ok && json_object_is_type(obj, json_type_object)) {
		Json *schema = json_object_object_get(obj, "schema");
		if (json_object_is_type(schema, json_type_int) &&
		    json_object_get_int64(schema) >= 2 && json_object_get_int64(schema) <= 4 &&
		    json_object_is_type(json_object_object_get(obj, "npu"), json_type_object) &&
		    json_object_is_type(json_object_object_get(obj, "tunnels"), json_type_object) &&
		    json_object_is_type(json_object_object_get(obj, "accounting"), json_type_object) &&
		    !has(obj, "age_ms") && finite_tree(obj))
			return obj;
	}
	json_object_put(obj);
	return NULL;
}

static Json *snapshot(int dir)
{
	struct stat st;
	int fd = openat(dir, "npu.json", O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
	if (fd < 0)
		return NULL;
	size_t used = 0;
	if (!fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size <= LIMIT) {
		while (used <= LIMIT) {
			ssize_t n = read(fd, buf + used, sizeof(buf) - used);
			if (n < 0 && errno == EINTR)
				continue;
			if (n <= 0) {
				if (n < 0)
					used = 0;
				break;
			}
			used += (size_t)n;
		}
	}
	close(fd);
	return decode(used);
}

static int64_t age(Json *obj)
{
	Json *tick = json_object_object_get(obj, "sample_mono_ms");
	if (!json_object_is_type(tick, json_type_int))
		return -1;
	int64_t start = json_object_get_int64(tick);
	int64_t now = uptime_ms();
	return start < 0 || now < start ? -1 : now - start;
}

static Json *fresh(int dir, int ttl_ms)
{
	Json *obj = snapshot(dir);
	if (obj) {
		int64_t elapsed = age(obj);
		if (elapsed >= 0 && elapsed < ttl_ms)
			return obj;
		json_object_put(obj);
	}
	return NULL;
}

/* Avoid a timeout process and cap memory even for a misbehaving provider.
 * All inherited cache descriptors close on exec. Bound the wait after EOF
 * too, in case a provider closes stdout before exiting. */
static Json *run(const char *provider, int timeout_ms)
{
	int fds[2], status = 0;
	int64_t start = clock_ms();
	if (start < 0 || pipe2(fds, O_CLOEXEC))
		return NULL;
	pid_t pid = fork();
	if (!pid) {
		if (setpgid(0, 0) || dup2(fds[1], STDOUT_FILENO) < 0)
			_exit(126);
		close(fds[0]);
		close(fds[1]);
		execl(provider, provider, (char *)NULL);
		_exit(127);
	}
	close(fds[1]);
	if (pid < 0) {
		close(fds[0]);
		return NULL;
	}
	struct pollfd fd = { .fd = fds[0], .events = POLLIN };
	size_t used = 0;
	bool eof = false;
	int backoff = 1;
	while (used <= LIMIT) {
		int64_t now = clock_ms();
		if (now < 0 || now - start >= timeout_ms)
			break;
		if (eof) {
			pid_t rc = waitpid(pid, &status, WNOHANG);
			if (rc == pid) {
				close(fds[0]);
				return WIFEXITED(status) && !WEXITSTATUS(status) ? decode(used) : NULL;
			}
			if (rc < 0 && errno != EINTR)
				break;
			int remaining = timeout_ms - (int)(now - start);
			poll(NULL, 0, backoff < remaining ? backoff : remaining);
			if (backoff < 16)
				backoff *= 2;
			continue;
		}
		int rc = poll(&fd, 1, timeout_ms - (int)(now - start));
		if (rc < 0 && errno == EINTR)
			continue;
		if (rc <= 0)
			break;
		ssize_t n = read(fd.fd, buf + used, sizeof(buf) - used);
		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0)
			break;
		eof = n == 0;
		used += (size_t)n;
	}
	close(fds[0]);
	kill(-pid, SIGKILL);
	kill(pid, SIGKILL);
	/* Never block the RPC on a driver stuck in uninterruptible sleep.
	 * This short-lived helper exits immediately after the fallback reply. */
	(void)waitpid(pid, NULL, WNOHANG);
	return NULL;
}

static bool publish(int dir, Json *obj)
{
	size_t len;
	const char *encoded = json_object_to_json_string_length(obj, JSON_C_TO_STRING_PLAIN, &len);
	if (!encoded || len >= LIMIT)
		return false;
	memcpy(buf, encoded, len);
	buf[len++] = '\n';
	/* The exclusive writer lock covers the temporary file and rename. */
	if (unlinkat(dir, "npu.json.new", 0) && errno != ENOENT)
		return false;
	int fd = openat(dir, "npu.json.new", O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
	if (fd < 0)
		return false;
	size_t off = 0;
	while (off < len) {
		ssize_t n = write(fd, buf + off, len - off);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			break;
		off += (size_t)n;
	}
	if (!close(fd) && off == len && !renameat(dir, "npu.json.new", dir, "npu.json"))
		return true;
	unlinkat(dir, "npu.json.new", 0);
	return false;
}

static Json *refresh(int dir, const char *provider, bool reader, bool watch)
{
	Json *obj = NULL;
	if (reader) {
		obj = fresh(dir, TTL_MS);
		if (obj || access(provider, X_OK))
			return obj;
	}
	int lock = openat(dir, "npu.lock", O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
	if (lock < 0)
		return NULL;
	struct stat st;
	int64_t start = clock_ms();
	if (start < 0 || fstat(lock, &st) || !S_ISREG(st.st_mode))
		goto done;
	while (flock(lock, LOCK_EX | LOCK_NB)) {
		if (!reader || errno != EWOULDBLOCK)
			goto done;
		int64_t now = clock_ms();
		if (now < 0 || now - start >= 400)
			goto done;
		poll(NULL, 0, 25);
	}
	/* A reader can populate the cache just before a watched round.
	 * Coalesce those samples without extending the reader's stale limit. */
	if ((reader || watch) && (obj = fresh(dir, reader ? TTL_MS : 2000)))
		goto done;
	/* Age includes all time spent collecting the snapshot. */
	int64_t tick = uptime_ms();
	time_t wall = time(NULL);
	if (tick < 0 || wall == (time_t)-1)
		goto done;
	obj = run(provider, reader ? 2000 : 12000);
	if (!obj)
		goto done;
	if (has(obj, "sample_mono_ms") || has(obj, "sampled_at") || uptime_ms() < tick)
		goto invalid;
	json_object_object_add(obj, "sampled_at", json_object_new_int64(wall));
	json_object_object_add(obj, "sample_mono_ms", json_object_new_int64(tick));
	if (publish(dir, obj))
		goto done;
invalid:
	json_object_put(obj);
	obj = NULL;
done:
	close(lock);
	return obj;
}

static void reply(int dir, Json *obj)
{
	if (!obj) {
		struct stat st;
		if (fstatat(dir, "npu.json", &st, AT_SYMLINK_NOFOLLOW) && errno == ENOENT) {
			puts("{\"available\":false,\"coverage\":\"collector_pending\"}");
			return;
		}
		goto invalid;
	}
	if (has(obj, "sample_mono_ms")) {
		int64_t elapsed = age(obj);
		if (elapsed < 0)
			goto invalid;
		json_object_object_add(obj, "age_ms", json_object_new_int64(elapsed));
	}
	const char *encoded = json_object_to_json_string_ext(obj, JSON_C_TO_STRING_PLAIN);
	if (encoded) {
		puts(encoded);
		return;
	}
invalid:
	puts("{\"available\":false,\"coverage\":\"collector_invalid\"}");
}

int main(int argc, char **argv)
{
	if (argc != 4)
		return 2;
	bool rpc = !strcmp(argv[3], "rpc");
	bool reader = rpc || !strcmp(argv[3], "read");
	bool watch = !strcmp(argv[3], "watch");
	if (!reader && !watch && strcmp(argv[3], "collect"))
		return 2;
	signal(SIGCHLD, SIG_DFL);
	int dir = open(argv[1], O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
	if (dir < 0)
		return 1;
	Json *obj = refresh(dir, argv[2], reader, watch);
	if (rpc) {
		if (!obj)
			obj = snapshot(dir);
		reply(dir, obj);
	}
	json_object_put(obj);
	close(dir);
	return 0;
}
