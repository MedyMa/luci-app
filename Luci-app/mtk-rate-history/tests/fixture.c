// SPDX-License-Identifier: GPL-2.0-only
#define main sampler_main
#include "history.c"
#undef main
#include <assert.h>

int main(int argc, char **argv)
{
	struct stat st;
	assert(argc == 2 && !stat("/proc/self/ns/net", &st));
	int fd = open(argv[1], O_RDWR|O_CREAT|O_EXCL, 0600);
	assert(fd >= 0 && !ftruncate(fd, size));
	struct reading ports[2] = {
		{ .key = { "br-lan", 4, st.st_ino } },
		{ .key = { "br-wan", 5, st.st_ino } }
	};
	for (unsigned i = 1; i <= 70; ++i) {
		ports[0].data = (struct sample){5000*i, i, 2*i};
		publish_links(fd, ports, i % 2 + 1);
	}
	assert(!slots[2].count);
	for (unsigned i = 1; i <= 30; ++i) {
		struct reading eip = { {"auto", 41, 0}, {3000*i, (1ULL << 55)+i, i} };
		store(fd, 0, &eip);
	}
	assert(pwrite(fd, slots, sizeof(slots), 0) == sizeof(slots));
	return close(fd);
}
