/* SPDX-License-Identifier: BSD-3-Clause */
#include <rte_ethdev.h>
int zc_join(unsigned port, int sim, struct rte_ether_addr *addr);
int zc_start(void);
int zc_poll(void);
void zc_leave(unsigned port);
uint16_t zc_rx(unsigned port, uint16_t eth_id, struct rte_mempool *pool,
               struct rte_mbuf **pkts, uint16_t cap, struct rte_eth_stats *st);
uint16_t zc_tx(unsigned port, struct rte_mbuf **pkts, uint16_t cap,
               struct rte_eth_stats *st);
int zc_test(const uint16_t *ports);
int zc_online(void);
