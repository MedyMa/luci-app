// SPDX-License-Identifier: BSD-3-Clause
// RAM-only init. No login shell, writable boot media, or network control socket.
#define _GNU_SOURCE
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/wait.h>
#include <sys/ioctl.h>
#include <linux/watchdog.h>
#include <time.h>
#include <unistd.h>
#include <errno.h>
#include <termios.h>

static int watchdog=-1;
static long now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC,&t);
    return t.tv_sec;
}
static void fallback(const char *msg) {
    fprintf(stderr,"FALLBACK %s, reboot to unchanged boot medium\n",msg);
    sleep(1);
    reboot(RB_AUTOBOOT);
    for (;;) pause();
}
static void ping(void) {
    if (watchdog>=0 && ioctl(watchdog, WDIOC_KEEPALIVE,0)<0) fallback("watchdog");
}
static int serial_ready(void) {
    char buf[128]={0};
    int fd=open("/sys/class/tty/console/active",O_RDONLY|O_CLOEXEC);
    if (fd<0) return 0;
    ssize_t n=read(fd,buf,sizeof(buf)-1);
    close(fd);
    return n>0 && !strcmp(buf,"ttyS0\n") && isatty(0);
}
static pid_t launch(int *reader, const char *mode) {
    int p[2];
    if (pipe2(p,O_NONBLOCK|O_CLOEXEC)) fallback("pipe");
    pid_t pid=fork();
    if (!pid) {
        close(p[0]);
        if (dup2(p[1],3)<0 || fcntl(3,F_SETFD,0)<0) _exit(126);
        if (p[1]!=3) close(p[1]);
        close(0);
        if(open("/dev/null",O_RDONLY)!=0) _exit(126);
        execl("/usr/sbin/dpdk","dpdk",mode,(char *)NULL);
        _exit(127);
    }
    close(p[1]);
    if (pid<0) fallback("fork");
    *reader=p[0];
    return pid;
}
static void terminate(pid_t pid) {
    if(pid<=0) return;
    for(int i=0;i<40;i++) {
        if(i==0) kill(pid,SIGTERM);
        if(i==15) kill(pid,SIGKILL);
        if(waitpid(pid,NULL,WNOHANG)==pid) return;
        usleep(100000);
    }
    fallback("worker stuck in kernel");
}
static void mounts(void) {
    if(mount("devtmpfs","/dev","devtmpfs",MS_NOSUID,NULL) ||
       mount("proc","/proc","proc",MS_NOSUID|MS_NODEV|MS_NOEXEC,NULL) ||
       mount("sysfs","/sys","sysfs",MS_NOSUID|MS_NODEV|MS_NOEXEC,NULL) ||
       mount("tmpfs","/run","tmpfs",MS_NOSUID|MS_NODEV,NULL))
        fallback("mount");
    int tty=open("/dev/console",O_RDWR|O_NOCTTY);
    if(tty<0) fallback("console");
    for(int i=0;i<3;i++) if(dup2(tty,i)<0) fallback("serial");
    if(tty>2) close(tty);
}
int main(void) {
    if(getpid()!=1) return 2;
    setbuf(stdout,NULL);
    // The x86 integration fixture execs this binary after loading its mock.
    if (access("/proc/self/status",F_OK)) mounts();
    puts("R4 DMA LAB | RAM ONLY | no default forwarding");
    long expiry=now()+180, deadline=0, retry=0, healthy=0;
    int reader=-1, active=0, attempt=0, armed=0, verified=0, testing=0;
    pid_t worker=0;
    puts("SERIAL READY: status | test | start-sfp | stop | return");
    for (;;) {
        long t=now();
        if(t>=expiry) {terminate(worker); fallback("lease expired");}
        ping();
        if(armed && !serial_ready()) {terminate(worker); fallback("serial lost");}
        if(armed && !worker && t>=retry) {
            worker=launch(&reader,"dma-exclusive");
            printf("STARTING pid=%d\n",worker);
            deadline=t+22;
        }
        struct pollfd fds[2]={{0,POLLIN,0},{reader,POLLIN,0}};
        if(poll(fds,2,200)<0 && errno!=EINTR) fallback("poll");
        if(fds[0].revents & (POLLERR|POLLHUP|POLLNVAL)) {
            terminate(worker);
            fallback("console lost");
        }
        if(fds[0].revents & POLLIN) {
            char cmd[96];
            ssize_t n=read(0,cmd,sizeof(cmd)-1);
            if(n<1 || cmd[n-1]!='\n') continue;
            cmd[n-1]=0;
            if (!strcmp(cmd,"return") || !strcmp(cmd,"stop")) {
                terminate(worker);
                fallback("manual stop");
            } else if(!strcmp(cmd,"test") && !armed && !worker) {
                worker=launch(&reader,"dma-selftest");
                verified=0; testing=1;
                deadline=t+30;
            } else if(!strcmp(cmd,"start-sfp") && !armed && !worker) {
                if(!serial_ready()) {puts("BLOCKED serial management unavailable"); continue;}
                if(!verified) {puts("BLOCKED run test first");continue;}
                watchdog=open("/dev/watchdog0",O_WRONLY|O_CLOEXEC);
                int timeout=20;
                if(watchdog<0 || ioctl(watchdog,WDIOC_SETTIMEOUT,&timeout)<0 ||
                   timeout<5 || timeout>60) fallback("hardware watchdog unavailable");
                armed=1;
                expiry=t+900;
            } else if(!strcmp(cmd,"status")) {
                printf("STATE %s pid=%d retries=%d lease=%ld serial=%d\n",
                    active?"active":testing?"test":armed?"starting":"idle",
                    worker,attempt,expiry-t,serial_ready());
            } else puts("DENIED");
        }
        if(!worker) continue;
        if(armed && (fds[1].revents & POLLIN)) {
            char hb[64];
            ssize_t n=read(reader,hb,sizeof(hb));
            if(n>0 && hb[0]=='H') {
                if(!active) {printf("ACTIVE pid=%d\n",worker);healthy=t;}
                active=1;
                deadline=t+4;
                if(t-healthy>=60) attempt=0;
            }
        }
        int st;
        if(waitpid(worker,&st,WNOHANG)!=worker) {
            if(t<deadline) {if(fds[1].revents&POLLHUP) usleep(50000);continue;}
            puts("WORKER TIMEOUT");
            terminate(worker);
            st=-1;
        }
        close(reader);reader=-1;worker=0;active=0;
        if(testing) {testing=0;verified=(st==0);puts(verified?"SELFTEST PASS":"SELFTEST FAIL");continue;}
        if(++attempt>2) fallback("retry limit");
        retry=t+attempt*2;
        printf("RETRY %d\n",attempt);
    }
}
