// SPDX-License-Identifier: Apache-2.0
#ifndef ROUTER_STATUS_CACHE_H
#define ROUTER_STATUS_CACHE_H

#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdio.h>
#include <sys/stat.h>
#include <unistd.h>

/* Only RAM publications use this helper. The kernel's sysfs paths may be
 * symlinks. Never wait on a pipe or accept a device in place of a cache. */
static inline FILE *cache_open(const char *path, off_t limit)
{
	struct stat st;
	int fd = open(path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
	if (fd < 0)
		return NULL;
	if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size > limit) {
		close(fd);
		errno = EINVAL;
		return NULL;
	}
	FILE *fp = fdopen(fd, "r");
	if (!fp) {
		int saved = errno;
		close(fd);
		errno = saved;
	}
	return fp;
}

/* Return 1 for one complete text record, -1 for one rejected record, or
 * 0 at EOF. Embedded NULs never hide an already consumed newline. */
static inline int text_line(FILE *fp, char *line, size_t cap)
{
	size_t n = 0;
	bool bad = false;
	int c;
	while ((c = getc_unlocked(fp)) != EOF && c != '\n') {
		if (!c || n + 1 >= cap)
			bad = true;
		else
			line[n++] = c;
	}
	line[n] = 0;
	if (bad)
		return -1;
	return n || c != EOF;
}

#endif
