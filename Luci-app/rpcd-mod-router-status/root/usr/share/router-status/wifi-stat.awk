BEGIN {
    tx_ok = tx_fail = rx_ok = rx_crc = temperature = -1
    OFS = "\t"
}

function counter(value) {
    # An invalid counter can still be followed by a numeric PER field.
    sub(/^[^=]*=[[:space:]]*/, "", value)
    if (value !~ /^[0-9]+([[:space:]]|,|$)/) return -1
    sub(/[^0-9].*$/, "", value)
    return value
}

/^Tx success[[:space:]]*=/ { tx_ok = counter($0); next }
/^Tx fail count[[:space:]]*=/ { tx_fail = counter($0); next }
/^Rx success[[:space:]]*=/ { rx_ok = counter($0); next }
/^Rx with CRC[[:space:]]*=/ { rx_crc = counter($0); next }

/^CurrentTemperature[[:space:]]*=/ {
    value = $0
    sub(/^[^=]*=[[:space:]]*/, "", value)
    sub(/[[:space:]]*$/, "", value)
    if (value ~ /^[0-9]+$/ && value + 0 <= 150) temperature = value + 0
    next
}

END { printf "%s\t%s\t%s\t%s\t%s\n", tx_ok, tx_fail, rx_ok, rx_crc, temperature }
