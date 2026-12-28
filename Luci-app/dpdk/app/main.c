// SPDX-License-Identifier: BSD-3-Clause
#include <errno.h>
#include <fcntl.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <rte_eal.h>
#include <rte_cycles.h>
#include <rte_ethdev.h>
#include <rte_pause.h>
#include "dpdk_uio.h"
#include "lab.h"
#include <net/if.h>
#include <sys/resource.h>
#include <stdlib.h>
#include <sched.h>

static volatile sig_atomic_t quit;
static void done(int sig) { (void)sig; quit = 1; }
static const char *names[] = {"net_dpdk_uio0","net_dpdk_uio1"};
static uint16_t ports[2];
static int transfer(unsigned dir)
{
    struct rte_mbuf *pkts[32];
    uint16_t n = rte_eth_rx_burst(ports[dir],0,pkts,RTE_DIM(pkts));
    if (!n) return 0;
    uint16_t sent = rte_eth_tx_burst(ports[1-dir],0,pkts,n);
    for (unsigned i=sent; i<n; i++) rte_pktmbuf_free(pkts[i]);
    if (n != sent) return -1;
    return sent;
}
static int conflict(void)
{
    const char *paths[] = { "/sys/module/mtkhnat", "/sys/module/mtk_hnat",
        "/sys/module/warp", "/sys/module/mtk_warp", "/sys/module/whnat",
        "/sys/module/npu", "/sys/module/mtk_npu", "/dev/npu-dpdk",
        "/sys/module/mt_wifi", "/sys/module/mt_wifi7",
        "/sys/module/mtk_hwifi", "/sys/module/mtk_wed", "/sys/module/en_npu" };
    if (access("/sys/module", R_OK | X_OK)) return 1;
    for (unsigned i=0; i<RTE_DIM(paths); i++)
        if (!access(paths[i],F_OK) || errno!=ENOENT) return 1;
    return 0;
}

/* This thread owns RX tail and TX head. Check unsigned ring distances
 * before refreshing the pair lease, including across 32-bit wraparound. */
static int queues_ready(const struct dpdk_map *map)
{
    return __atomic_load_n(&map->online, __ATOMIC_ACQUIRE) &&
        __atomic_load_n(&map->rx.head, __ATOMIC_ACQUIRE) - map->rx.tail <= SLOTS &&
        map->tx.head - __atomic_load_n(&map->tx.tail, __ATOMIC_ACQUIRE) <= SLOTS;
}

static int forward(void)
{
    if (!lab_map(0) || !lab_map(1) || conflict() || lab_activate()) return 1;
    uint64_t check=0;
    while (!quit) {
        for (unsigned i=0;i<2;i++)
            if (!queues_ready(lab_map(i))) return 1;
        uint64_t now=rte_get_timer_cycles();
        if (now>=check) {
            if (conflict() || lab_heartbeat()) return 1;
            check=now+rte_get_timer_hz()/4;
        }
        int a=transfer(0), b=transfer(1);
        if (a<0 || b<0) return 1;
        if (!(a+b)) rte_pause();
    }
    return 0;
}

int main(int argc, char **argv)
{
    if (argc>=2 && !strcmp(argv[1],"npu")) return filter_cmd(argc-2,argv+2);
    int mirror=argc==3 && !strcmp(argv[1],"mirror");
    const char *iface=mirror ? argv[2] : NULL;
    unsigned index=0;
    char source[64];
    if (mirror) {
        const char allowed[]="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-";
        if (!*iface || strlen(iface)>=IF_NAMESIZE || strspn(iface,allowed)!=strlen(iface) ||
            !strcmp(iface,"lo") || !(index=if_nametoindex(iface))) return 2;
        struct rlimit limit={0,0};
        if (setrlimit(RLIMIT_CORE,&limit) || prctl(PR_SET_PDEATHSIG,SIGTERM) || getppid()==1)
            return 1;
        if (setpriority(PRIO_PROCESS,0,10)) return 1;
        snprintf(source,sizeof(source),"--vdev=net_af_packet0,iface=%s",iface);
        names[0]="net_af_packet0";
    } else if (argc!=2 || strcmp(argv[1],"forward-lab") || conflict()) {
        return 2;
    }
    signal(SIGINT,done); signal(SIGTERM,done);
    int cpu=sched_getcpu();
    if (cpu<0 || cpu>=RTE_MAX_LCORE) return 1;
    char core[16];
    snprintf(core,sizeof(core),"%d",cpu);
    const char *opts[] = {"dpdk","-l",core,"--no-pci","--no-huge","--no-shconf",
        "--no-telemetry","-m","32","--log-level=warning",
        mirror?source:"--vdev=net_dpdk_uio0",mirror?NULL:"--vdev=net_dpdk_uio1",NULL};
    char buf[RTE_DIM(opts)][64], *args[RTE_DIM(opts)]={0};
    for (unsigned i=0; opts[i]; i++) {
        snprintf(buf[i],sizeof(buf[i]),"%s",opts[i]);
        args[i]=buf[i];
    }
    /* AF_PACKET binds during EAL init. Finish the known-answer probes
     * before the socket can accumulate a burst during those sleeps. */
    if (mirror && !quit) monitor_prepare(&quit);
    if (quit || rte_eal_init(RTE_DIM(args)-1-mirror,args)<0) return 1;
    int result=1;
    unsigned started=0;
    struct rte_mempool *pool=rte_pktmbuf_pool_create("dpdk_pool",1023,0,0,RTE_MBUF_DEFAULT_BUF_SIZE,SOCKET_ID_ANY);
    if (!pool) goto out;
    for (unsigned i=0;i<(mirror?1u:2u);i++) {
        struct rte_eth_conf conf={0};
        if (rte_eth_dev_get_port_by_name(names[i],&ports[i]) ||
            rte_eth_dev_configure(ports[i],1,1,&conf) ||
            rte_eth_rx_queue_setup(ports[i],0,SLOTS,SOCKET_ID_ANY,NULL,pool) ||
            rte_eth_tx_queue_setup(ports[i],0,SLOTS,SOCKET_ID_ANY,NULL) ||
            rte_eth_dev_start(ports[i])) goto out;
        started++;
    }
    result=mirror ? monitor(iface,index,ports[0],&quit) : forward();

out:
    while (started) rte_eth_dev_stop(ports[--started]);
    uint16_t id;
    RTE_ETH_FOREACH_DEV(id) rte_eth_dev_close(id);
    if (pool) rte_mempool_free(pool);
    if (rte_eal_cleanup()) return 1;
    return result;
}
