BEGIN { OFS = "\t" }

function unsigned_counter(value) {
    return value ~ /^[0-9]+$/ && (length(value) < 20 ||
        (length(value) == 20 && ("x" value) <= "x18446744073709551615"))
}

# Keep baselines as decimal strings. Subtract high and low digits separately
# so even counters beyond awk's exact integer range retain small increments.
function delta(current, previous, diff) {
    if (!unsigned_counter(current) || !unsigned_counter(previous)) return -1
    current = substr("00000000000000000000" current, length(current) + 1)
    previous = substr("00000000000000000000" previous, length(previous) + 1)
    # Prefix both halves equally to prevent octal interpretation of padding.
    diff = (("1" substr(current, 1, 14)) - ("1" substr(previous, 1, 14))) * 1000000
    diff += ("1" substr(current, 15)) - ("1" substr(previous, 15))
    return diff < 0 || diff > 9007199254740991 ? -1 : diff
}

$1 == "P" && NF == 9 && $3 ~ /^[0-9]+$/ {
    name = $2
    previous_time[name] = $3 + 0
    for (i = 4; i <= 9; i++) baseline[name, i] = $i
    seen[name] = 1
    next
}

$1 == "C" && NF == 9 && $3 ~ /^[0-9]+$/ {
    if (!unsigned_counter($8) || !unsigned_counter($9)) next
    name = $2
    at = $3 + 0
    print "N" substr($0, 2)

    if (!seen[name] || at <= previous_time[name]) next
    elapsed = at - previous_time[name]
    rx_delta = delta($8, baseline[name, 8])
    tx_delta = delta($9, baseline[name, 9])
    if (rx_delta < 0 || tx_delta < 0 || elapsed > 300) next

    tx_percent = "-"
    ok_delta = delta($4, baseline[name, 4])
    fail_delta = delta($5, baseline[name, 5])
    if (ok_delta >= 0 && fail_delta >= 0 && ok_delta + fail_delta > 0)
        tx_percent = sprintf("%.1f", 100 * fail_delta / (ok_delta + fail_delta))

    rx_percent = "-"
    ok_delta = delta($6, baseline[name, 6])
    crc_delta = delta($7, baseline[name, 7])
    if (ok_delta >= 0 && crc_delta >= 0 && ok_delta + crc_delta > 0)
        rx_percent = sprintf("%.1f", 100 * crc_delta / (ok_delta + crc_delta))

    print "H", sprintf("%.0f", at), name, sprintf("%.0f", rx_delta / elapsed),
        sprintf("%.0f", tx_delta / elapsed), tx_percent, rx_percent
}
