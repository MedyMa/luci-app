// SPDX-License-Identifier: Apache-2.0
/* Direct projection of the existing system counters and temperature cache. */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <glob.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "cache.h"

int metrics(void);

static const char *setting(const char *key, const char *fallback)
{
	const char *s = getenv(key);
	return s && *s ? s : fallback;
}

static bool read_line(const char *path, char *s, int size)
{
	FILE *fp = fopen(path, "r");
	if (!fp)
		return false;
	bool ok = text_line(fp, s, size) == 1;
	fclose(fp);
	return ok;
}

static void cpu(void)
{
	char line[512], *p, *word;
	uint64_t total = 0, idle = 0;
	if (!read_line(setting("PROC_STAT_PATH", "/proc/stat"), line, sizeof(line)))
		return;
	p = line;
	word = strsep(&p, " \t");
	if (strcmp(word, "cpu"))
		return;
	for (int i = 0; i < 8; i++) {
		char *end;
		if (!p)
			return;
		p += strspn(p, " \t");
		if (!isdigit((unsigned char)*p))
			return;
		errno = 0;
		uint64_t v = strtoull(p, &end, 10);
		if (errno || (*end && !isspace((unsigned char)*end)) || v > UINT64_MAX - total)
			return;
		total += v;
		if (i == 3 || i == 4)
			idle += v;
		p = end;
	}
	printf("\"total\":\"%"PRIu64"\",\"idle\":\"%"PRIu64"\"", total, idle);
}

static bool decimal(const char *s, int64_t *value)
{
	char *end;
	if (*s != '-' && !isdigit((unsigned char)*s))
		return false;
	errno = 0;
	*value = strtoll(s, &end, 10);
	return !errno && end != s && !*end;
}

static void sensor(const char *kind, const char *name, int64_t value, int64_t at)
{
	static const char *sep = "";
	if (value < -20000 || value > 150000 || !*name)
		return;
	for (const char *s = name; *s; s++)
		if (!isalnum((unsigned char)*s) && !strchr("_.-", *s))
			return;
	printf("%s{\"kind\":\"%s\",\"name\":\"%s\",\"celsius\":\"%.1f\","
	       "\"sampled_at\":\"%"PRId64"\"}", sep, kind, name, value / 1000.0, at);
	sep = ",";
}

static void sensors(bool disk, int64_t now)
{
	char pattern[PATH_MAX], namefile[PATH_MAX], type[128], value[64];
	const char *root = disk ? setting("HWMON_ROOT", "/sys/class/hwmon")
				: setting("THERMAL_ROOT", "/sys/class/thermal");
	const char *suffix = disk ? "/hwmon*/temp*_input" : "/thermal_zone*/temp";
	glob_t paths = {0};
	if (snprintf(pattern, sizeof(pattern), "%s%s", root, suffix) >= (int)sizeof(pattern))
		return;
	if (!glob(pattern, 0, NULL, &paths)) {
		for (size_t i = 0; i < paths.gl_pathc; i++) {
			const char *path = paths.gl_pathv[i], *slash = strrchr(path, '/');
			int64_t milli;
			if (!slash || slash - path >= PATH_MAX - 6)
				continue;
			snprintf(namefile, sizeof(namefile), "%.*s/%s", (int)(slash - path), path,
				 disk ? "name" : "type");
			if (!read_line(namefile, type, sizeof(type)))
				continue;
			if (disk) {
				if (strcmp(type, "nvme") && strcmp(type, "drivetemp"))
					continue;
			} else if (strcmp(type, "cpu-thermal") && strcmp(type, "cpu_thermal") &&
				   strcmp(type, "soc-thermal") && strcmp(type, "soc_thermal") &&
				   strncmp(type, "mt7988", 6)) {
				continue;
			}
			if (read_line(path, value, sizeof(value)) && decimal(value, &milli))
				sensor(disk ? "disk" : "cpu", type, milli, now);
		}
	}
	globfree(&paths);
}

static void wifi(int64_t now)
{
	char path[PATH_MAX], line[512];
	if (snprintf(path, sizeof(path), "%s/wifi-temperatures.tsv",
		     setting("STATE_DIR", "/tmp/router-status")) >= (int)sizeof(path))
		return;
	FILE *fp = cache_open(path, 256 * sizeof(line));
	if (!fp)
		return;
	int status;
	while ((status = text_line(fp, line, sizeof(line)))) {
		char *p = line;
		int64_t at, value;
		if (status < 0)
			continue;
		char *stamp = strsep(&p, "\t");
		char *name = strsep(&p, "\t");
		if (p && decimal(stamp, &at) && at >= 0 && at <= now && now - at <= 180 &&
		    decimal(p, &value) && value >= 0 && value <= 150)
			sensor("wifi", name, value * 1000, at);
	}
	fclose(fp);
}

int metrics(void)
{
	int64_t now = time(NULL);
	const char *override = getenv("TEMPERATURE_NOW");
	if (override && *override && (!decimal(override, &now) || now < 0))
		now = time(NULL);
	fputs("{\"cpu\":{", stdout);
	cpu();
	printf("},\"sampled_at\":\"%"PRId64"\",\"temperatures\":[", now);
	sensors(false, now);
	sensors(true, now);
	wifi(now);
	puts("]}");
	return ferror(stdout) != 0;
}
