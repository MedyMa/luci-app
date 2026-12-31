// SPDX-License-Identifier: Apache-2.0
/* Read the collector's RAM publication only. Each viewer renews the watch
 * marker independently, without issuing PPE scans or NPU requests. */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include "acceleration.h"
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include "cache.h"

static struct json_object *snapshot(const char *path, const char **reason)
{
	char buf[4097];
	FILE *fp = cache_open(path, sizeof(buf) - 1);
	if (!fp) {
		if (errno != ENOENT)
			*reason = "invalid";
		return NULL;
	}
	*reason = "invalid";
	size_t n = fread(buf, 1, sizeof(buf), fp);
	bool valid = n && n < sizeof(buf) && !ferror(fp) && !memchr(buf, 0, n);
	fclose(fp);
	if (!valid)
		return NULL;
	buf[n] = 0;
	return parse_snapshot(buf, n);
}

struct json_object *parse_snapshot(const char *buf, size_t n)
{
	struct json_tokener *tok = json_tokener_new();
	if (!tok)
		return NULL;
	json_tokener_set_flags(tok, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
	struct json_object *obj = json_tokener_parse_ex(tok, buf, (int)n);
	if (obj && json_tokener_get_error(tok) != json_tokener_success) {
		json_object_put(obj);
		obj = NULL;
	}
	json_tokener_free(tok);
	return obj;
}

/* Version 1 permits incomplete snapshots. Do not manufacture fields for
 * unavailable engines or coerce strings to booleans or counters. */
static bool optional(struct json_object *obj, const char *key, enum json_type type)
{
	struct json_object *v;
	return !json_object_object_get_ex(obj, key, &v) || json_object_is_type(v, type);
}

static bool compatible(struct json_object *obj)
{
	struct json_object *v;
	if (!optional(obj, "available", json_type_boolean) ||
	    !optional(obj, "sampled_at", json_type_string) ||
	    !optional(obj, "interval", json_type_int) ||
	    !optional(obj, "coverage", json_type_string))
		return false;
	if (json_object_object_get_ex(obj, "ppe", &v)) {
		const char *keys[] = { "engines", "capacity", "bound", "ipv4", "ipv6", "other" };
		if (!json_object_is_type(v, json_type_object) ||
		    !optional(v, "available", json_type_boolean) || !optional(v, "unit", json_type_string))
			return false;
		for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); i++)
			if (!optional(v, keys[i], json_type_int))
				return false;
	}
	if (json_object_object_get_ex(obj, "wed", &v) &&
	    (!json_object_is_type(v, json_type_object) || !optional(v, "module_loaded", json_type_boolean)))
		return false;
	if (json_object_object_get_ex(obj, "npu", &v) &&
	    (!json_object_is_type(v, json_type_object) ||
	     !optional(v, "module_loaded", json_type_boolean) || !optional(v, "available", json_type_boolean) ||
	     !optional(v, "percent_milli", json_type_int) || !optional(v, "core_count", json_type_int)))
		return false;
	return true;
}

static bool uptime_seconds(int64_t *now)
{
	char buf[128], *end;
	const char *path = getenv("PROC_UPTIME_PATH");
	FILE *fp = fopen(path && *path ? path : "/proc/uptime", "r");
	if (!fp)
		return false;
	bool ok = text_line(fp, buf, sizeof(buf)) == 1 && isdigit((unsigned char)buf[0]);
	fclose(fp);
	if (!ok)
		return false;
	*now = strtoll(buf, &end, 10);
	return end - buf <= 10 && (*end == '.' || !*end || isspace((unsigned char)*end));
}

static void watch(const char *dir, int64_t now)
{
	char tmp[PATH_MAX], dest[PATH_MAX];
	if (snprintf(tmp, sizeof(tmp), "%s/acceleration.watch.XXXXXX", dir) >= (int)sizeof(tmp) ||
	    snprintf(dest, sizeof(dest), "%s/acceleration.watch", dir) >= (int)sizeof(dest))
		return;
	int fd = mkstemp(tmp);
	if (fd < 0)
		return;
	bool ok = dprintf(fd, "%"PRId64"\n", now) > 0;
	if (close(fd) || !ok || rename(tmp, dest))
		unlink(tmp);
}

/* Forward the original JSON only after validating its envelope. */
static int status_reply(const char *buf, size_t n)
{
	static const char *const required[] = { "npu", "tunnels", "accounting" };
	struct json_object *obj = n ? parse_snapshot(buf, n) : NULL, *v = NULL;
	bool valid = obj && json_object_is_type(obj, json_type_object) &&
	             json_object_object_get_ex(obj, "schema", &v) && json_object_is_type(v, json_type_int) &&
	             json_object_get_int64(v) >= 2 && json_object_get_int64(v) <= 4;
	for (size_t i = 0; valid && i < sizeof(required) / sizeof(required[0]); i++)
		valid = json_object_object_get_ex(obj, required[i], &v) && json_object_is_type(v, json_type_object);
	if (obj) json_object_put(obj);
	puts(valid ? buf : "{\"available\":false,\"coverage\":\"provider_invalid\"}");
	return ferror(stdout) != 0;
}

/* The trusted wrapper appends NUL, three decimal exit digits and LF after
 * timeout exits. Keep the JSON off the shell's heap and argument list.
 * Allow one final provider LF, and read one extra byte to detect overflow. */
static int provider(bool usage)
{
	size_t limit = usage ? 1024 : 131072, cap = 0, used = 0;
	char *buf = NULL;
	int rc = -1, code = 0, result;
	while (used < limit + 7) {
		size_t next = cap ? cap * 2 : 4096;
		if (next > limit + 7) next = limit + 7;
		char *more = realloc(buf, next);
		if (!more) goto failed;
		buf = more;
		cap = next;
		used += fread(buf + used, 1, cap - used, stdin);
		if (ferror(stdin)) goto failed;
		if (used < cap) break;
	}
	if (used < 5 || used > limit + 6 || buf[used-5] || buf[used-1] != '\n')
		goto failed;
	for (size_t i = used-4; i < used-1; i++) {
		if (buf[i] < '0' || buf[i] > '9') goto failed;
		code = code * 10 + buf[i] - '0';
	}
	if (code > 255) goto failed;
	rc = code;
	used -= 5;
	if (used && buf[used-1] == '\n') buf[--used] = 0;
	if (rc || used > limit) goto failed;
	if (memchr(buf, 0, used)) used = 0;
	result = usage ? usage_reply(buf, used) : status_reply(buf, used);
	free(buf);
	return result;
failed:
	free(buf);
	if (usage || rc <= 0)
		puts("{\"available\":false,\"coverage\":\"provider_failed\"}");
	else
		printf("{\"available\":false,\"coverage\":\"provider_failed\",\"exit\":%d}\n", rc);
	return ferror(stdout) != 0;
}

int main(int argc, char **argv)
{
	if (argc == 2 && !strcmp(argv[1], "status"))
		return provider(false);
	if (argc == 2 && !strcmp(argv[1], "usage"))
		return provider(true);
	if (argc == 2 && !strcmp(argv[1], "collect"))
		return acceleration_collect();
	if (argc != 1)
		return 1;
	const char *dir = getenv("STATE_DIR"), *reason = "no_sample";
	struct json_object *schema, *sample, *obj = NULL;
	char path[PATH_MAX];
	int64_t now;
	if (!dir || !*dir)
		dir = "/tmp/router-status";
	umask(077);
	if ((access(dir, F_OK) == 0 || mkdir(dir, 0700) == 0 || errno == EEXIST) &&
	    snprintf(path, sizeof(path), "%s/acceleration.json", dir) < (int)sizeof(path))
		obj = snapshot(path, &reason);

	/* Always take the clock after the read, even at a publication boundary. */
	if (!uptime_seconds(&now)) {
		puts("{\"schema\":1,\"available\":false,\"coverage\":\"invalid_uptime\"}");
		goto done;
	}
	watch(dir, now);
	if (obj && json_object_is_type(obj, json_type_object) &&
	    json_object_object_get_ex(obj, "schema", &schema) &&
	    json_object_is_type(schema, json_type_int) && json_object_get_int64(schema) == 1 &&
	    json_object_object_get_ex(obj, "sampled_uptime", &sample) &&
	    json_object_is_type(sample, json_type_int)) {
		int64_t at = json_object_get_int64(sample);
		if (at < 0 || at > INT64_C(9999999999))
			reason = "invalid";
		else if (at > now)
			reason = "clock_reset";
		else if (now - at > 20)
			reason = "stale";
		else if (compatible(obj)) {
			struct json_object *checked = json_object_new_int64(now);
			if (checked && !json_object_object_add(obj, "checked_uptime", checked)) {
				const char *json = json_object_to_json_string_ext(obj, JSON_C_TO_STRING_PLAIN);
				if (json) {
					puts(json);
					goto done;
				}
			} else if (checked) {
				json_object_put(checked);
			}
		}
	}
	printf("{\"schema\":1,\"available\":false,\"coverage\":\"%s\",\"checked_uptime\":%"PRId64"}\n",
	       reason, now);
done:
	if (obj)
		json_object_put(obj);
	return ferror(stdout) != 0;
}
