// SPDX-License-Identifier: Apache-2.0
#ifndef ROUTER_STATUS_ACCELERATION_H
#define ROUTER_STATUS_ACCELERATION_H

#include <json-c/json.h>
#include <stddef.h>

struct json_object *parse_snapshot(const char *buf, size_t len);
int acceleration_collect(void);
int usage_reply(const char *buf, size_t n);

#endif
