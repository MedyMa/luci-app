// SPDX-License-Identifier: GPL-2.0-only
// Optional history snapshot for device identities already selected by status.
#define _GNU_SOURCE
#include "read-ring.h"

int main(int argc, char **argv)
{
	struct target targets[6] = {0};
	unsigned n = 0;
	bool crypto = argc == 4 && !strcmp(argv[1], "eip");
	if (crypto) {
		if (target_aes(targets, argv+2)) n++;
	} else if (argc >= 6 && argc <= 26 && !((argc-2)%4) && !strcmp(argv[1], "net")) {
		for (int i = 2; i < argc; i += 4) {
			struct target t = {0};
			if (!target_net(&t, argv+i)) continue;
			unsigned j = 0;
			while (j < n && strcmp(t.role, targets[j].role)) j++;
			if (j == n) targets[n++] = t;
		}
	}
	if (n) snapshot(targets, n, crypto);
	const char *sep = "";
	putchar('{');
	for (unsigned i = 0; i < n; i++) {
		const struct target *t = &targets[i];
		if (!t->count) continue;
		printf("%s\"%s\":[", sep, t->role);
		sep = ",";
		const char *q = crypto ? "\"" : "";
		for (unsigned j = 0; j < t->count; j++) {
			struct sample p = t->points[j];
			printf("%s[%" PRIu64 ",%s%" PRIu64 "%s,%s%" PRIu64 "%s]",
			       j ? "," : "", p.ms, q, p.first, q, q, p.second, q);
		}
		putchar(']');
	}
	puts("}");
	return 0;
}
