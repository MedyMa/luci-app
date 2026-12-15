/* SPDX-License-Identifier: BSD-3-Clause */
#include <signal.h>
#include <stdint.h>
int monitor(const char *iface, unsigned index, uint16_t port, volatile sig_atomic_t *quit);
struct dpdk_map *lab_map(unsigned id);
int filter_cmd(int argc, char **argv);
int lab_activate(void);
int lab_heartbeat(void);
