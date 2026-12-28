// SPDX-License-Identifier: GPL-2.0-only
/* Linux host fixtures. All paths are relative to a temporary directory. */
#define _GNU_SOURCE
#include <assert.h>
#include <ctype.h>
#define HISTORY_PATH "ring"
#include "../src/mtk-status.h"
#define SAMPLE "sample"
#define HNAT "./"
#define PROBE "probe"
#define NET "./"
#define SAFE_INT (UINT64_C(1) << 53)
#define MIRROR "dpdkmirror0"
static const char *const aps[] = { "ra0", "rai0", "rax0" };
#include "../../luci-app-dpdk/src/monitor.h"

static void save(const char *path, const char *data)
{
	FILE *f = fopen(path, "w");
	assert(f && fputs(data, f) >= 0 && !fclose(f));
}

static void driver_rows(void)
{
	char *fields[7];
	char valid[] = "ready 1 2 3 4 5 6 18446744073709551615\n";
	char huge[] = "ready 1 2 3 4 5 6 18446744073709551616\n";
	char partial[] = "ready 1 2 3 4 5 6 7";
	char extra[] = "ready 1 2 3 4 5 6 7 8\n";
	assert(eq(gcm_row(valid, fields), "ready") && eq(fields[6], "18446744073709551615"));
	assert(!gcm_row(huge, fields) && !gcm_row(partial, fields) && !gcm_row(extra, fields));
#define ROW "XFRM STATE: spi 0x1, cdrt_idx   3: INBOUND\n\tState: configured\n" \
            "\tHost bytes: 18446744073709551615\n\tHost packets (TX submitted / RX delivered): 1\n"
	char rows[] = ROW ROW;
	char bad[] = ROW "XFRM STATE:";
	struct direction d[2] = {0};
	assert(parse_sa(rows, d) && d[1].active == 2 && d[1].packets == 2 && !d[0].active);
	Json *out = json_object_new_object();
	digits(out, "bytes", d[1].bytes);
	assert(eq(string(out, "bytes"), "36893488147419103230"));
	assert(!parse_sa(bad, d));
	json_object_put(out);
	struct target t = { .key = {"auto", 41, 0}, .now = 90000 };
	snapshot(&t, 1, true);
	assert(t.count == 22);
	Json *history = series(&t, true);
	Json *row = json_object_array_get_idx(history, 21);
	assert(eq(json_object_get_string(json_object_array_get_idx(row, 1)), "36028797018963998"));
	json_object_put(history);
}

static void ledger(void)
{
#define PREFACE "experimental_enabled=1\n"
#define ENGINE "ppe=0 mib_read_bytes=12 ct_written_bytes=6 poll_active_owned_slots=3 " \
               "read_error=0 unknown_loss_events=0 unowned_bytes=2 paused=0 quarantine=0\n"
	save("accounting", PREFACE ENGINE "ps_runtime=1 busy=0 blocked=1\n");
	Json *hw = ppe_snapshot();
	assert(count_of(hw, "ps_blocked") == 1 && count_of(hw, "mib_read_bytes") == 12);
	json_object_put(hw);
	char dup[] = PREFACE ENGINE ENGINE;
	char loss[] = PREFACE ENGINE "ppe=0 bridge_bytes=5 bridge_active=0 bridge_stale=0 bridge_nomem=0\n";
	assert(!parse_ledger(dup) && !parse_ledger(loss));
	char partial[] = PREFACE ENGINE "ipv6_account_engines=2\npoll_enabled=0\n";
	assert(!parse_ledger(partial));
	char full[] = PREFACE ENGINE "ipv6_account_engines=1\npoll_enabled=1\n";
	hw = parse_ledger(full);
	assert(hw && count_of(hw, "ct_written_bytes") == 6);
	json_object_put(hw);
	/* A long diagnostics section must not hide the final engine. */
	char large[32770];
	memset(large, 'x', sizeof(large));
	memcpy(large, PREFACE, sizeof(PREFACE)-1);
	memcpy(large + 20000, "\n" ENGINE, sizeof("\n" ENGINE));
	save("accounting", large);
	hw = ppe_snapshot();
	assert(hw && count_of(hw, "mib_read_bytes") == 12);
	json_object_put(hw);
	memset(large + 20000, 'x', sizeof(large) - 20000);
	memcpy(large + sizeof(large) - sizeof("\n" ENGINE), "\n" ENGINE, sizeof("\n" ENGINE));
	save("accounting", large);
	assert(!ppe_snapshot());
}

static void sealed(void)
{
	Json *ports = parse_object("{\"lan\":{\"name\":\"br-lan\",\"index\":4,\"sample\":true,"
	                           "\"wireless\":[{\"index\":6},{\"index\":7},{\"index\":8}]}}");
	Json *row = parse_object("{\"pid\":99,\"index\":4,\"name\":\"br-lan\",\"source\":\"lan\","
	                         "\"stats\":{\"frames\":1,\"bytes\":64,\"ipv4\":1,\"ipv6\":0,"
	                         "\"arp\":0,\"tagged\":0,\"duration_ms\":1,\"limited\":false,"
	                         "\"ps_session\":\"abc\"}}");
	num(row, "time", now_ms());
	save(SAMPLE, json_object_to_json_string(row));
	Json *valid = current_sample(pending_sample(99), 99, ports, NULL);
	assert(valid && !probing(99) && !pending_sample(100));
	json_object_put(valid);
	num(row, "time", now_ms()+50000);
	save(SAMPLE, json_object_to_json_string(row));
	assert(!pending_sample(99));
	assert(!current_sample(json_object_get(row), 99, ports, NULL));
	num(row, "time", now_ms());
	num(row, "index", 5);
	assert(!matches(row, 99, ports, NULL));
	num(row, "index", 4);
	if (DPDK_RADIO) {
		flag(row, "follow_wifi", true);
		add(row, "radio_indices", json_tokener_parse("[6,7,8]"));
		assert(matches(row, 99, ports, "lan") && !matches(row, 99, ports, "wan"));
		add(row, "radio_indices", json_tokener_parse("[6,7,10]"));
		assert(!matches(row, 99, ports, "lan"));
	}
	Json *job = parse_object("{\"session\":\"abc\",\"state\":\"queued\",\"token\":\"private\","
	                         "\"window\":{\"x\":1},\"request_id\":42}");
	num(job, "stamp", now_ms());
	save(PROBE, json_object_to_json_string(job));
	Json *result = probe_status(row, NULL);
	Json *last = field(result, "last");
	assert(eq(string(result, "gate"), "busy") && yes(last, "train") &&
	       !has(last, "token") && !has(last, "window") && !has(last, "request_id"));
	json_object_put(result);
	flag(job, "unicast", true);
	save(PROBE, json_object_to_json_string(job));
	result = probe_status(row, NULL);
	assert(!field(result, "last"));
	json_object_put(result);
	Json *stats = field(row, "stats");
	num(stats, "npu_frames", 2);
	assert(!valid_sample(stats));
	num(stats, "npu_frames", 1);
	flag(stats, "frames", true);
	assert(!valid_sample(stats));
	json_object_put(job);
	json_object_put(row);
	json_object_put(ports);
}

int main(void)
{
	uint64_t value;
	assert(decimal("18446744073709551615", &value) && value == UINT64_MAX);
	assert(decimal("00000000000000000001", &value) && value == 1);
	assert(!decimal("18446744073709551616", &value));
	assert(!decimal("000000000000000000000", &value));
	assert(!decimal("1x", &value) && !decimal("", &value));
	driver_rows();
	ledger();
	sealed();
	puts("native status fixtures passed");
	return 0;
}
