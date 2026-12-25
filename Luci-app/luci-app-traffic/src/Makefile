.NOTPARALLEL:
.PHONY: compile install clean

compile: connections

connections: connections.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -o $@ $< $(LDFLAGS)

install: compile
	install -d $(DESTDIR)/usr/share/traffic
	install -m 0755 connections $(DESTDIR)/usr/share/traffic/connections

clean:
	rm -f connections
