.NOTPARALLEL:
.PHONY: compile install clean

compile: connections observer libtraffic.so npu-cache

connections: connections.c observe.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -o $@ $< $(LDFLAGS)

observer: observer.c packets.c observe.h packets.h dns.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -o $@ observer.c packets.c $(LDFLAGS) -ljson-c

libtraffic.so: window.c identity.c observe.h dns.h
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -fPIC -shared -o $@ window.c identity.c $(LDFLAGS)

npu-cache: npu-cache.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra -o $@ $< $(LDFLAGS) -ljson-c

install: compile
	install -d $(DESTDIR)/usr/share/traffic
	install -m 0755 connections observer libtraffic.so npu-cache $(DESTDIR)/usr/share/traffic/

clean:
	rm -f connections observer libtraffic.so npu-cache
