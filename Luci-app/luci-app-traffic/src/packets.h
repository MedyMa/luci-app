// SPDX-License-Identifier: Apache-2.0
#ifndef TRAFFIC_PACKETS_H
#define TRAFFIC_PACKETS_H

#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>

#define CAPTURE 4096

// One observer instance per process and control epoch.
void observe_packet(const unsigned char *raw, size_t size, double now, bool dns);
bool observe_snapshot(FILE *out, const char *token, double now);
void observe_reset(void);

#endif
