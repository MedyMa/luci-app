// SPDX-License-Identifier: GPL-2.0-only
// One writer. Fixed-size little-endian records in tmpfs, never packet data.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <net/if.h>
#include <sched.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "history.h"
static uint64_t stamp(void)
{
	struct timespec t;
	if (clock_gettime(CLOCK_MONOTONIC, &t)) exit(1);
	return (uint64_t)t.tv_sec*1000 + t.tv_nsec/1000000;
}

static bool same(const struct key *a, const struct key *b)
{
	return a->id == b->id && a->ns == b->ns && !strcmp(a->name, b->name);
}

static void store(int fd, unsigned i, const struct reading *r)
{
	struct slot *slot = slots+i;
	unsigned capacity = i ? NET_COUNT : AES_COUNT;
	if (!same(&slot->key, &r->key))
		*slot = (struct slot){.key=r->key};
	size_t pos = (i ? AES_COUNT+(i-1)*NET_COUNT : 0) + slot->next;
	if (pwrite(fd, &r->data, sizeof(r->data), base+pos*sizeof(r->data)) != sizeof(r->data)) exit(1);
	slot->next = (slot->next+1)%capacity;
	if (slot->count < capacity) slot->count++;
}

static bool read_attr(const char *path, char *buf, size_t len)
{
	int fd = open(path,O_RDONLY|O_CLOEXEC);
	if (fd < 0) return false;
	ssize_t n = read(fd,buf,len-1);
	close(fd);
	if (n < 1 || (size_t)n == len-1 || buf[n-1]!='\n') return false;
	buf[n-1]=0;
	return true;
}

/* Parse the same versioned rows as the live EIP RPC. A partial read,
 * extra field or overflowing counter invalidates the complete sample. */
static bool fields(const char *s, const char *tag, unsigned count, uint64_t *out)
{
	size_t len = strlen(tag);
	if (strncmp(s, tag, len)) return false;
	s += len;
	for (unsigned i = 0; i < count; i++) {
		if (*s++ != ' ') return false;
		size_t digits = strspn(s, "0123456789");
		if (!digits || digits > 20) return false;
		errno = 0;
		out[i] = strtoull(s, NULL, 10);
		if (errno) return false;
		s += digits;
	}
	return !*s;
}

static bool aes(struct reading *r)
{
	struct stat st, after;
	char state[256], stats[256], mode[8], verify[8];
	uint64_t counters[7];
	if (stat(EIP,&st) ||
	    !read_attr(EIP "/parameters/prefer_hw",mode,sizeof(mode)) ||
	    (strcmp(mode,"Y") && strcmp(mode,"N")) ||
	    !read_attr(EIP "/parameters/gcm_stats",state,sizeof(state)) ||
	    !fields(state,"ready",7,counters) ||
	    !read_attr(EIP "/parameters/managed_stats",stats,sizeof(stats)) ||
	    !fields(stats,"1",6,counters) ||
	    !read_attr(EIP "/parameters/prefer_hw",verify,sizeof(verify)) ||
	    strcmp(mode,verify) || stat(EIP,&after) || st.st_ino != after.st_ino)
		return false;
	*r=(struct reading){.key={.id=st.st_ino},.data={stamp(),counters[0],counters[1]}};
	strcpy(r->key.name,mode[0]=='Y' ? "auto" : "cpu");
	return true;
}
// /proc/net/dev uses the same 64-bit device counters as ip -s link.
// Do not query the NPU, dump client tables, or invoke ip/ubus per tick.
static unsigned links(struct reading *rows, unsigned n, uint64_t ns, bool lab)
{
	FILE *f=fopen("/proc/net/dev","re");
	if (!f) return n;
	int sock=socket(AF_INET,SOCK_DGRAM|SOCK_CLOEXEC,0);
	char line[512];
	while (sock>=0 && n<MAX_PORTS && fgets(line,sizeof(line),f)) {
		struct ifreq req={0};
		uint64_t rx, tx;
		if (sscanf(line," %15[^:]: %" SCNu64 " %*s %*s %*s %*s %*s %*s %*s %" SCNu64,
		           req.ifr_name,&rx,&tx)!=3 || !strcmp(req.ifr_name,"lo")) continue;
		if (lab && strcmp(req.ifr_name,"dpdkmirror0") &&
		    strcmp(req.ifr_name,"dpdklab0") && strcmp(req.ifr_name,"dpdklab1")) continue;
		if (ioctl(sock,SIOCGIFFLAGS,&req) ||
		    (req.ifr_flags & (IFF_UP|IFF_RUNNING))!=(IFF_UP|IFF_RUNNING) ||
		    ioctl(sock,SIOCGIFINDEX,&req) || req.ifr_ifindex<=0) continue;
		rows[n]=(struct reading){.key={.id=req.ifr_ifindex,.ns=ns},.data={stamp(),rx,tx}};
		memcpy(rows[n++].key.name,req.ifr_name,IFNAMSIZ);
	}
	if (sock>=0) close(sock);
	fclose(f);
	return n;
}

static unsigned interfaces(struct reading *rows)
{
	struct stat st;
	if (stat("/proc/self/ns/net",&st)) return 0;
	unsigned n=links(rows,0,st.st_ino,false);
	// A lab namespace may have the same ifindices as the main namespace.
	int lab=open(LAB,O_RDONLY|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK);
	if (lab>=0) {
		int home=open("/proc/self/ns/net",O_RDONLY|O_CLOEXEC);
		if (home>=0 && !fstat(lab,&st) && !setns(lab,CLONE_NEWNET)) {
			n=links(rows,n,st.st_ino,true);
			if (setns(home,CLONE_NEWNET)) exit(1);
		}
		if (home>=0) close(home);
		close(lab);
	}
	return n;
}

static void publish_links(int fd, const struct reading *rows, unsigned n)
{
	bool used[MAX_PORTS]={0};
	// Keep active slots stable even when an unrelated device disappears.
	for (unsigned i=1;i<=MAX_PORTS;i++) {
		if (!slots[i].count) continue;
		unsigned j=0;
		while (j<n && !same(&slots[i].key,&rows[j].key)) j++;
		if (j==n) slots[i]=(struct slot){0};
		else { store(fd,i,&rows[j]); used[j]=true; }
	}
	unsigned i=1;
	for (unsigned j=0;j<n;j++) if (!used[j]) {
		while (i<=MAX_PORTS && slots[i].count) i++;
		if (i<=MAX_PORTS) store(fd,i++,&rows[j]);
	}
}

int main(void)
{
	int fd=open(HISTORY_PATH,O_RDWR|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);
	if (fd<0 || lockf(fd,F_TLOCK,0) || flock(fd,LOCK_EX) || ftruncate(fd,0) || ftruncate(fd,size) ||
	    flock(fd,LOCK_UN)) return 1;
	uint64_t net_at=0, aes_at=0;
	for (;;) {
		uint64_t now=stamp();
		bool net_due=now>=net_at, aes_due=now>=aes_at;
		struct reading rows[MAX_PORTS], a;
		unsigned n=net_due ? interfaces(rows) : 0;
		bool ok=aes_due && aes(&a);
		/* An absent EIP driver needs one invalidation, then no writes. */
		bool publish=net_due || ok || (aes_due && slots[0].count);
		if (publish && flock(fd,LOCK_EX)) return 1;
		if (net_due) {
			publish_links(fd,rows,n);
			net_at=now+5000;
		}
		if (aes_due) {
			if (ok) store(fd,0,&a);
			else slots[0]=(struct slot){0};
			aes_at=now+3000;
		}
		if (publish) {
			size_t len=net_due ? sizeof(slots) : sizeof(slots[0]);
			if (pwrite(fd,slots,len,0)!=(ssize_t)len || flock(fd,LOCK_UN)) return 1;
		}
		uint64_t until=net_at<aes_at ? net_at : aes_at;
		struct timespec t={.tv_sec=until/1000,.tv_nsec=until%1000*1000000};
		int rc;
		do rc=clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&t,NULL); while (rc==EINTR);
		if (rc) return 1;
	}
}
