# Shared by the init script and the 10-second watcher. Read runtime files
# as data only. The last explicit ACL port takes priority over the first
# non-standard DNS port, irrespective of their order in the file.
agh_passwall_cache() {
	local file="/tmp/etc/$1/var"
	[ -s "$file" ] || return 1
	awk -F '=' -v field="$2" '
		function valid(v) { return v ~ /^[0-9]+$/ && v+0 >= 1 && v+0 <= 65535 }
		field == "conf" {
			if ($1 == "GLOBAL_DNSMASQ_CONF") conf = $2
			next
		}
		{
			key = tolower($1)
			if (key !~ /dns/ || key !~ /port/) next
			v = $2
			gsub(/^"|"$/, "", v)
			if ($1 == "ACL_default_dns_port") acl = v
			if (other == "" && valid(v) && v+0 != 53) other = v
		}
		END {
			if (field == "conf") {
				gsub(/^"|"$/, "", conf)
				if (conf != "") print conf
			} else if (valid(acl)) print acl
			else if (other != "") print other
		}' "$file" 2>/dev/null
}

agh_front_port() {
	local vendor="$1" chain port option
	case "$vendor" in
		passwall) chain=PSW_DNS ;;
		passwall2) chain=PSW2_DNS ;;
		*) return 1 ;;
	esac
	# A list of command substitutions would evaluate all fallbacks up front.
	port=$(agh_passwall_cache "$vendor" port)
	if ! is_valid_port "$port"; then
		port=$(
			{
				if ! command -v nft >/dev/null 2>&1 || ! nft list chain inet "$vendor" "$chain" 2>/dev/null; then
					iptables -t nat -S "$chain" 2>/dev/null
				fi
			} | awk '
				match($0, /redirect[[:space:]]+to[[:space:]]*:[0-9]+|--to-ports[[:space:]]+[0-9]+/) {
					port = substr($0, RSTART, RLENGTH)
					sub(/^[^0-9]+/, "", port)
					print port
					exit
				}'
		)
	fi
	for option in dns_port dns_forward_port; do
		is_valid_port "$port" && break
		port=$(uci -q get "$vendor.@global[0].$option" 2>/dev/null)
	done
	is_valid_port "$port" || return 1
	printf '%s\n' "$port"
}
