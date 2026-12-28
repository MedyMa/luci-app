// SPDX-License-Identifier: BSD-3-Clause
/* Exclusive dual-port NETSYS v3 PMD. */
#include <errno.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <rte_mbuf.h>
#include <ethdev_driver.h>
#include <bus_vdev_driver.h>
#include <ethdev_vdev.h>
#include "zc_api.h"
#define FRAME 1522U
struct dma_port {
    unsigned id;
    uint16_t port_id;
    struct rte_mempool *pool;
    struct rte_ether_addr addr;
    struct rte_eth_stats stats;
};
static uint16_t receive(void *arg, struct rte_mbuf **pkts, uint16_t count)
{
    struct dma_port *p = arg;
    return zc_rx(p->id, p->port_id, p->pool, pkts, count, &p->stats);
}
static uint16_t transmit(void *arg, struct rte_mbuf **pkts, uint16_t count)
{
    struct dma_port *p = arg;
    return zc_tx(p->id, pkts, count, &p->stats);
}
static int info(struct rte_eth_dev *dev, struct rte_eth_dev_info *i)
{
    (void)dev;
    i->max_mac_addrs = i->max_rx_queues = i->max_tx_queues = 1;
    i->max_rx_pktlen = FRAME;
    i->max_mtu = 1500;
    i->min_rx_bufsize = FRAME;
    return 0;
}
static int setup_rx(struct rte_eth_dev *d, uint16_t i, uint16_t n, unsigned socket,
                    const struct rte_eth_rxconf *conf, struct rte_mempool *pool)
{
    struct dma_port *p = d->data->dev_private;
    (void)n; (void)socket; (void)conf;
    if (i || !pool) return -EINVAL;
    p->pool = pool;
    d->data->rx_queues[i] = p;
    return 0;
}
static int setup_tx(struct rte_eth_dev *d, uint16_t i, uint16_t n, unsigned socket,
                    const struct rte_eth_txconf *conf)
{
    (void)n; (void)socket; (void)conf;
    if (i) return -EINVAL;
    d->data->tx_queues[i] = d->data->dev_private;
    return 0;
}
static int update(struct rte_eth_dev *d, int wait)
{
    (void)wait;
    struct rte_eth_link link = { .link_speed = RTE_ETH_SPEED_NUM_UNKNOWN,
        .link_duplex = RTE_ETH_LINK_FULL_DUPLEX,
        .link_status = d->data->dev_started && zc_online() };
    return rte_eth_linkstatus_set(d, &link);
}
static int config(struct rte_eth_dev *d)
{
    return d->data->nb_rx_queues == 1 && d->data->nb_tx_queues == 1 ? 0 : -EINVAL;
}
static int start(struct rte_eth_dev *d)
{
    d->data->rx_queue_state[0] = d->data->tx_queue_state[0] = RTE_ETH_QUEUE_STATE_STARTED;
    return 0;
}
static int stop(struct rte_eth_dev *d)
{
    d->data->rx_queue_state[0] = d->data->tx_queue_state[0] = RTE_ETH_QUEUE_STATE_STOPPED;
    d->data->dev_link.link_status = RTE_ETH_LINK_DOWN;
    return 0;
}
static int stats(struct rte_eth_dev *d, struct rte_eth_stats *s)
{
    struct dma_port *p = d->data->dev_private;
    *s = p->stats;
    return 0;
}
static int release(struct rte_eth_dev *d)
{
    struct dma_port *p = d->data->dev_private;
    d->data->mac_addrs = NULL;
    zc_leave(p->id);
    return 0;
}
static const struct eth_dev_ops ops = {
    .dev_configure=config, .dev_infos_get=info, .dev_start=start, .dev_stop=stop,
    .dev_close=release, .link_update=update, .stats_get=stats,
    .rx_queue_setup=setup_rx, .tx_queue_setup=setup_tx
};
static int probe(struct rte_vdev_device *v)
{
    const char *name = rte_vdev_device_name(v);
    int id = !strcmp(name,"net_mt7988_dma0") ? 0 : !strcmp(name,"net_mt7988_dma1") ? 1 : -1;
    if (id < 0 || rte_eal_process_type() != RTE_PROC_PRIMARY) return -EINVAL;
    struct rte_eth_dev *d = rte_eth_vdev_allocate(v,sizeof(struct dma_port));
    if (!d) return -ENOMEM;
    struct dma_port *p = d->data->dev_private;
    p->id = id;
    p->port_id = d->data->port_id;
    const char *arg = rte_vdev_device_args(v);
    int sim = !strcmp(arg, "offline=1");
    int rc = sim || !strcmp(arg, "exclusive=1") ? zc_join(id,sim,&p->addr) : -EINVAL;
    if (rc) { rte_eth_dev_release_port(d); return rc; }
    d->data->mac_addrs = &p->addr;
    d->dev_ops = &ops;
    d->rx_pkt_burst = receive;
    d->tx_pkt_burst = transmit;
    rte_eth_dev_probing_finish(d);
    return 0;
}
static int remove_port(struct rte_vdev_device *v)
{
    struct rte_eth_dev *d = rte_eth_dev_allocated(rte_vdev_device_name(v));
    if (!d) return 0;
    release(d);
    return rte_eth_dev_release_port(d);
}
static struct rte_vdev_driver dma_driver = { .probe=probe, .remove=remove_port };
RTE_PMD_REGISTER_VDEV(net_mt7988_dma, dma_driver);
