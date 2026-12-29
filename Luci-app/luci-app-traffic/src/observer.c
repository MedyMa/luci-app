// SPDX-License-Identifier: Apache-2.0
#define _GNU_SOURCE
#include "packets.h"
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <json-c/json.h>
#include <linux/filter.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <poll.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define MAX_DEVS 4
struct control {
    char dev[MAX_DEVS * IF_NAMESIZE], mode[16], token[33];
};

static bool request(struct control *ctl)
{
    int fd = open("observer.json", O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return false;
    char raw[512];
    ssize_t n = read(fd, raw, sizeof(raw));
    close(fd);
    if (n <= 0 || (size_t)n == sizeof(raw) || memchr(raw, 0, n)) return false;
    raw[n] = 0;
    struct json_tokener *tok = json_tokener_new_ex(4);
    if (!tok) return false;
    json_tokener_set_flags(tok, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    struct json_object *obj = json_tokener_parse_ex(tok, raw, (int)n + 1);
    bool parsed = json_tokener_get_error(tok) == json_tokener_success;
    json_tokener_free(tok);
    bool valid = false;
    if (!parsed || !obj || !json_object_is_type(obj, json_type_array) || json_object_array_length(obj) != 3)
        goto end;
    char *dest[] = {ctl->dev, ctl->mode, ctl->token};
    size_t sizes[] = {sizeof(ctl->dev), sizeof(ctl->mode), sizeof(ctl->token)};
    for (size_t i = 0; i < 3; i++) {
        struct json_object *part = json_object_array_get_idx(obj, i);
        if (!json_object_is_type(part, json_type_string)) goto end;
        const char *s = json_object_get_string(part);
        size_t len = (size_t)json_object_get_string_len(part);
        if (!len || len >= sizes[i] || strlen(s) != len) goto end;
        memcpy(dest[i], s, len + 1);
    }
    valid = (strcmp(ctl->mode, "independent") == 0 || strcmp(ctl->mode, "auto") == 0 ||
             strcmp(ctl->mode, "adguard") == 0) && strspn(ctl->token, "0123456789abcdef") == 32;
end:
    if (obj) json_object_put(obj);
    return valid;
}

// The symbolic branches below mirror observations.attach. Install on a
// protocol-zero socket first, so no unfiltered frame can enter its queue.
static bool attach(int fd, bool dns)
{
    enum { NEXT, V4, V6, UDP, TCP, HEADER, PREFIX, DROP, KEEP, LABELS };
    unsigned label[LABELS] = {0}, count = 0;
    struct sock_filter code[64];
#define MARK(name) (label[name] = count)
#define OP(op,k) (code[count++] = (struct sock_filter)BPF_STMT(op,k))
#define IF(op,k,y,n) (code[count++] = (struct sock_filter)BPF_JUMP(op,k,y,n))
    OP(0x30, 0);
    IF(0x15, 0x45, V4, NEXT);
    OP(0x54, 0xf0);
    IF(0x15, 0x60, V6, DROP);
    MARK(V4);
    OP(0x28, 6);
    IF(0x45, 0x3fff, DROP, NEXT);
    OP(0x01, 20);
    OP(0x30, 9);
    IF(0x15, 6, TCP, NEXT);
    IF(0x15, 17, UDP, DROP);
    MARK(V6);
    OP(0x01, 40);
    OP(0x30, 6);
    IF(0x15, 6, TCP, NEXT);
    IF(0x15, 17, UDP, DROP);
    MARK(UDP);
    if (dns) {
        OP(0x48, 0);
        IF(0x15, 53, KEEP, NEXT);
        OP(0x48, 2);
        IF(0x15, 53, KEEP, DROP);
    } else {
        OP(0x06, 0);
    }
    MARK(TCP);
    OP(0x48, 2);
    const unsigned ports[] = {80, 8080, 8000, 8880, 443, 8443};
    for (size_t i = 0; i < sizeof(ports)/sizeof(*ports); i++)
        IF(0x15, ports[i], HEADER, NEXT);
    IF(0x15, 9443, HEADER, DROP);
    MARK(HEADER);
    OP(0x50, 13);
    IF(0x45, 2, KEEP, NEXT);
    IF(0x45, 8, NEXT, PREFIX);
    OP(0x80, 0);
    IF(0x25, 768, PREFIX, NEXT);
    OP(0x48, 2);
    IF(0x15, 443, KEEP, NEXT);
    IF(0x15, 8443, KEEP, NEXT);
    IF(0x15, 9443, KEEP, NEXT);
    MARK(PREFIX);
    OP(0x50, 12);
    OP(0x54, 0xf0);
    OP(0x74, 2);
    OP(0x0c, 0);
    OP(0x07, 0);
    OP(0x48, 0);
    const unsigned starts[] = {0x1603, 0x4745, 0x504f, 0x4845, 0x5055, 0x4f50, 0x5041, 0x4445};
    for (size_t i = 0; i < sizeof(starts)/sizeof(*starts); i++)
        IF(0x15, starts[i], KEEP, NEXT);
    MARK(DROP);
    OP(0x06, 0);
    MARK(KEEP);
    OP(0x06, CAPTURE);
#undef MARK
#undef OP
#undef IF
    for (unsigned i = 0; i < count; i++) {
        if (code[i].jt) code[i].jt = label[code[i].jt] - i - 1;
        if (code[i].jf) code[i].jf = label[code[i].jf] - i - 1;
    }
    struct sock_fprog filter = {.len = count, .filter = code};
    return setsockopt(fd, SOL_SOCKET, SO_ATTACH_FILTER, &filter, sizeof(filter)) == 0;
}

static double seconds(clockid_t clock)
{
    struct timespec ts;
    if (clock_gettime(clock, &ts)) return 0;
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static bool publish(const char *token)
{
    static char buffer[16384];
    int fd = open("observed.json.new", O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return false;
    FILE *out = fdopen(fd, "w");
    if (!out) { close(fd); return false; }
    setvbuf(out, buffer, _IOFBF, sizeof(buffer));
    bool ok = observe_snapshot(out, token, seconds(CLOCK_REALTIME));
    if (fclose(out) || !ok || rename("observed.json.new", "observed.json")) {
        unlink("observed.json.new");
        return false;
    }
    return true;
}

// Only the primary LAN and the AP ports of the applied bridge. Do not
// tap the trunk as well: it would deliver duplicate DNS and TCP segments.
static bool monitor(struct pollfd *fds, const struct control *ctl)
{
    char names[sizeof(ctl->dev)], *list = names, *name[MAX_DEVS];
    unsigned index[MAX_DEVS], n = 0;
    bool dns = strcmp(ctl->mode, "adguard") != 0;
    memcpy(names, ctl->dev, sizeof(names));
    while (list) {
        if (n == MAX_DEVS) return false;
        name[n] = strsep(&list, ",");
        if (!*name[n] || strlen(name[n]) >= IF_NAMESIZE) return false;
        index[n] = if_nametoindex(name[n]);
        for (unsigned i = 0; i < n; ++i)
            if (index[i] == index[n]) return false;
        struct sockaddr_ll ll = {
            .sll_family = AF_PACKET, .sll_protocol = htons(ETH_P_ALL), .sll_ifindex = (int)index[n]
        };
        int fd = socket(AF_PACKET, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        fds[n] = (struct pollfd){.fd = fd, .events = POLLIN};
        if (!index[n] || fd < 0 || !attach(fd, dns) ||
            bind(fd, (struct sockaddr *)&ll, sizeof(ll))) return false;
        ++n;
    }
    double deadline = 0;
    unsigned count = 0, first = 0;
    for (;;) {
        double now = seconds(CLOCK_MONOTONIC);
        if (now >= deadline) {
            struct control next = {0};
            if (!request(&next) || memcmp(&next, ctl, sizeof(next))) return true;
            for (unsigned i = 0; i < n; ++i)
                if (if_nametoindex(name[i]) != index[i]) return true;
            if (!publish(ctl->token)) return false;
            deadline = now + 1;
            count = 0;
            continue;
        }
        int wait = (int)((deadline - now) * 1000) + 1;
        int ready = poll(fds, count < 1024 ? n : 0, wait);
        if (!ready || (ready < 0 && errno == EINTR)) continue;
        if (ready < 0) return false;
        // Share one budget and one parser across radios. Bound bursts so
        // a busy band cannot starve the others or delay a topology change.
        for (unsigned j = 0; j < n && count < 1024; ++j) {
            struct pollfd *p = &fds[(first + j) % n];
            if (p->revents & (POLLERR | POLLHUP | POLLNVAL)) return false;
            if (!(p->revents & POLLIN)) continue;
            for (unsigned k = 0; k < 32 && count < 1024; ++k) {
                unsigned char raw[CAPTURE];
                ssize_t len = recv(p->fd, raw, sizeof(raw), MSG_DONTWAIT);
                if (len < 0 && (errno == EINTR || errno == EAGAIN)) break;
                if (len <= 0) return false;
                ++count;
                observe_packet(raw, (size_t)len, seconds(CLOCK_REALTIME), dns);
            }
        }
        first = (first + 1) % n;
    }
}

int main(int argc, char **argv)
{
    if (argc != 2) return 2;
    umask(077);
    for (;;) {
        struct control ctl = {0};
        if (chdir(argv[1]) || !request(&ctl)) { sleep(2); continue; }
        struct pollfd fds[MAX_DEVS];
        for (unsigned i = 0; i < MAX_DEVS; ++i) fds[i].fd = -1;
        bool changed = monitor(fds, &ctl);
        for (unsigned i = 0; i < MAX_DEVS; ++i)
            if (fds[i].fd >= 0) close(fds[i].fd);
        observe_reset();
        if (!changed) sleep(2);
    }
}
