// SPDX-License-Identifier: Apache-2.0
// Exercise the exact filter generator and snapshot path without opening
// an AF_PACKET socket or requiring CAP_NET_RAW.
#define _GNU_SOURCE
#include <stdio.h>
#include <sys/socket.h>
#include <linux/filter.h>
static int capture(int fd, int level, int type, const void *value, socklen_t size)
{
    if (fd != -1 || level != SOL_SOCKET || type != SO_ATTACH_FILTER ||
        size != sizeof(struct sock_fprog)) return -1;
    const struct sock_fprog *program = value;
    return fwrite(program->filter, sizeof(*program->filter), program->len, stdout) == program->len ? 0 : -1;
}

#define setsockopt capture
#define main observer_main
#include "../src/observer.c"
#undef main
#undef setsockopt

int main(int argc, char **argv)
{
    if (argc != 3) return 2;
    bool dns = !strcmp(argv[2], "auto");
    if (!strcmp(argv[1], "filter")) return attach(-1, dns) ? 0 : 2;
    if (!strcmp(argv[1], "control")) {
        struct control c = {0};
        return request(&c) ? 0 : 2;
    }
    const char *token = "0123456789abcdef0123456789abcdef";
    double now;
    uint32_t n;
    unsigned char data[CAPTURE];
    while (fread(&now, sizeof(now), 1, stdin) == 1) {
        if (fread(&n, sizeof(n), 1, stdin) != 1 || n > CAPTURE) return 2;
        if (n) {
            if (fread(data, 1, n, stdin) != n) return 2;
            observe_packet(data, n, now, dns);
        } else {
            if (!observe_snapshot(stdout, token, now) || putchar('\n') < 0) return 2;
        }
    }
    observe_reset();
    return ferror(stdin) || ferror(stdout);
}
