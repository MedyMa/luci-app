// SPDX-License-Identifier: GPL-2.0-or-later
/* Build this only in the host test suite. GNU ld redirects the collector's
 * system calls to these fixtures. No wireless device or root access needed. */
#include <linux/genetlink.h>
#include <linux/nl80211.h>
#include <linux/wireless.h>
#include <poll.h>
#include <sys/socket.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static struct fixture {
	int flag;
	unsigned size, calls;
	uint8_t *data;
} rows[20];
static unsigned used;

void reset(void)
{
	while (used)
		free(rows[--used].data);
}

static struct fixture *find(int flag)
{
	for (unsigned i = 0; i < used; i++)
		if (rows[i].flag == flag)
			return &rows[i];
	return NULL;
}

int feed(int flag, const void *data, unsigned size)
{
	if (used >= 20 || !size || size > 65535 || find(flag))
		return -1;
	struct fixture *r = &rows[used++];
	*r = (struct fixture){.flag = flag, .size = size, .data = malloc(size)};
	if (!r->data)
		return -1;
	memcpy(r->data, data, size);
	return 0;
}

int calls(int flag)
{
	struct fixture *r = find(flag);
	return r ? (int)r->calls : -1;
}

int __wrap_open(const char *path, int flags, ...)
{
	(void)flags;
	static const struct {
		const char *name;
		int flag;
	} params[] = {
		{"link_stats_abi", 0x4d33}, {"mpdu_abi", 0x4d38},
		{"uplink_abi", 0x4d35}, {"dual_abi", 0x4d39},
		{"inform6_abi", 0x4d3b}, {"rate_retry_abi", 0x4d37},
		{"link_details_abi", 0x4d3d}, {"policy_abi", 0x4d3e}, {"eml_diag_abi", 0x4d3f}
	};
	for (unsigned i = 0; i < sizeof(params) / sizeof(*params); i++) {
		if (!strstr(path, params[i].name) || !find(params[i].flag))
			continue;
		int fds[2];
		if (pipe(fds))
			return -1;
		ssize_t n = write(fds[1], "1\n", 2);
		close(fds[1]);
		if (n == 2)
			return fds[0];
		close(fds[0]);
		return -1;
	}
	return -1;
}

FILE *__real_fopen(const char *path, const char *mode);
FILE *__wrap_fopen(const char *path, const char *mode)
{
	int flag = !strcmp(path, "/proc/net/dev") ? 0 : !strcmp(path, "/proc/stat") ? 1 :
		   !strcmp(path, "/proc/meminfo") ? 2 : !strcmp(path, "/proc/loadavg") ? 3 : -1;
	if (flag == -1 && strncmp(path, "/sys/", 5) && strncmp(path, "/proc/", 6))
		return __real_fopen(path, mode);
	struct fixture *r = find(flag);
	if (!r || strcmp(mode, "r"))
		return NULL;
	r->calls++;
	return fmemopen(r->data, r->size, "r");
}

/* The collector sees one family lookup followed by a multipart dump.
 * Supply enum values from the host UAPI, not a private numeric copy. */
int nl_key(unsigned i)
{
	static const int keys[] = {
		NL80211_CMD_NEW_STATION, NL80211_CMD_NEW_SURVEY_RESULTS, NL80211_ATTR_IFINDEX,
		NL80211_ATTR_MAC, NL80211_ATTR_STA_INFO, NL80211_STA_INFO_INACTIVE_TIME,
		NL80211_ATTR_SURVEY_INFO, NL80211_SURVEY_INFO_FREQUENCY, NL80211_SURVEY_INFO_IN_USE,
		NL80211_SURVEY_INFO_NOISE, NL80211_SURVEY_INFO_TIME, NL80211_SURVEY_INFO_TIME_BUSY,
		NL80211_SURVEY_INFO_TIME_TX, NL80211_SURVEY_INFO_TIME_BSS_RX
	};
	return i < sizeof(keys) / sizeof(*keys) ? keys[i] : -1;
}

static struct fixture *pending;

int __wrap_socket(int domain, int type, int protocol)
{
	(void)type;
	pending = NULL;
	if (domain != AF_NETLINK || protocol != NETLINK_GENERIC)
		return -1;
	int fds[2];
	if (pipe(fds))
		return -1;
	close(fds[1]);
	return fds[0];
}

ssize_t __wrap_sendto(int fd, const void *data, size_t size, int flags,
                      const struct sockaddr *addr, socklen_t len)
{
	(void)fd;
	(void)flags;
	(void)addr;
	(void)len;
	const struct nlmsghdr *h = data;
	if (h->nlmsg_len != size || h->nlmsg_seq < 1 || h->nlmsg_seq > 2)
		return -1;
	pending = find(3 + h->nlmsg_seq);
	return pending ? (ssize_t)size : -1;
}

int __wrap_poll(struct pollfd *fds, nfds_t n, int timeout)
{
	(void)fds;
	return n == 1 && timeout > 0 && pending;
}

ssize_t __wrap_recvmsg(int fd, struct msghdr *msg, int flags)
{
	(void)fd;
	(void)flags;
	struct fixture *r = pending;
	pending = NULL;
	if (!r || r->size > msg->msg_iov[0].iov_len)
		return -1;
	r->calls++;
	struct sockaddr_nl *sender = msg->msg_name;
	sender->nl_family = AF_NETLINK;
	memcpy(msg->msg_iov[0].iov_base, r->data, r->size);
	return r->size;
}

int __wrap_ioctl(int fd, unsigned long request, ...)
{
	(void)fd;
	va_list args;
	va_start(args, request);
	struct iwreq *req = va_arg(args, struct iwreq *);
	va_end(args);
	struct fixture *r = find(req->u.data.flags);
	if (!r || request != ((r->flag & 0xff00) == 0x4d00 ? 0x8bffu : 0x8be1u) ||
	    r->size > req->u.data.length)
		return -1;
	r->calls++;
	memcpy(req->u.data.pointer, r->data, r->size);
	req->u.data.length = r->size;
	return 0;
}
