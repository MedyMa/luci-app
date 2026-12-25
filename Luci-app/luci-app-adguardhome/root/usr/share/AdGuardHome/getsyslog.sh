#!/bin/sh
PATH="/usr/sbin:/usr/bin:/sbin:/bin"
# Keep the lock inode in place. The descriptor is released even on SIGKILL.
umask 077
pidfile=/var/run/AdGuardHomesyslog.pid
exec 9>/var/run/AdGuardHomesyslog.lock
flock -n 9 || exit 0
printf '%s\n' "$$" > "$pidfile" || exit 1
cleanup() {
	[ -z "$pid" ] || kill "$pid" 2>/dev/null
	rm -f /tmp/AdGuardHometmp.log /var/run/AdGuardHomesyslog "$pidfile"
}
pid=''
trap cleanup EXIT
trap 'exit 0' INT TERM HUP

# Limit the initial historical dump to 128 KB so that a large logd ring
# buffer does not cause a spike in /tmp (tmpfs) usage on startup.
logread -e AdGuardHome | tail -c 131072 > /tmp/AdGuardHometmp.log
logread -e AdGuardHome -f >> /tmp/AdGuardHometmp.log 9>&- &
pid=$!
echo "1" > /var/run/AdGuardHomesyslog
while true; do
	sleep 12 9>&-
	kill -0 "$pid" 2>/dev/null || { pid=''; exit 0; }
	# Rotate the syslog mirror if it exceeds 256 KB to prevent filling /tmp
	# (tmpfs = RAM).  Rewrite in-place so the logread -f fd stays valid.
	log_size=$(wc -c < /tmp/AdGuardHometmp.log 2>/dev/null || printf '0\n')
	if [ "${log_size:-0}" -gt 262144 ] 2>/dev/null; then
		tail -c 131072 /tmp/AdGuardHometmp.log > /tmp/AdGuardHometmp.log.new 2>/dev/null &&
			cat /tmp/AdGuardHometmp.log.new > /tmp/AdGuardHometmp.log 2>/dev/null
		rm -f /tmp/AdGuardHometmp.log.new
	fi
	watchdog=''
	IFS= read -r watchdog < /var/run/AdGuardHomesyslog || :
	[ "$watchdog" = 1 ] || exit 0
	echo "0" > /var/run/AdGuardHomesyslog
done
