#!/bin/bash
# Wi-Fi watchdog for garage_pi.
#
# Since 20 Nov 2026 wlan0 has gone dead for about 10 minutes at a time while
# wpa_supplicant still reports the link as up, so dhcpcd never notices. This
# pings the default gateway every CHECK_SECONDS. After FAIL_LIMIT failed checks
# in a row it asks wpa_supplicant to reassociate; if the gateway still doesn't
# answer after another FAIL_LIMIT checks, it takes wlan0 down and up. It never
# reboots, so PiAware keeps running. Everything it does goes to syslog as
# "wifiwatch".

CHECK_SECONDS=30
FAIL_LIMIT=2          # failed checks before acting (about a minute)
BOUNCE_GAP_SECONDS=300

IFACE=wlan0
fails=0
level=0               # 0 nothing done yet, 1 reassociated, 2 link bounced
down_since=0
last_bounce=0

log() { logger -t wifiwatch "$*"; }

gateway() { ip route show default dev "$IFACE" 2>/dev/null | awk '/^default/ {print $3; exit}'; }

reachable() {
    local gw
    gw=$(gateway)
    [ -n "$gw" ] && ping -n -q -I "$IFACE" -c 3 -i 1 -W 3 "$gw" >/dev/null 2>&1
}

wpa_state() { /sbin/wpa_cli -i "$IFACE" status 2>/dev/null | sed -n 's/^wpa_state=//p'; }

while true; do
    now=$(date +%s)
    if reachable; then
        if [ "$fails" -ge "$FAIL_LIMIT" ]; then
            log "gateway answering again after $((now - down_since)) s (level $level)"
        fi
        fails=0
        level=0
    else
        [ "$fails" -eq 0 ] && down_since=$now
        fails=$((fails + 1))
        state=$(wpa_state)
        if [ "$fails" -eq "$FAIL_LIMIT" ]; then
            log "gateway $(gateway) not answering for $((now - down_since)) s, wpa_state=$state, signal $(/sbin/iwconfig "$IFACE" 2>/dev/null | sed -n 's/.*Signal level=\(-\?[0-9]*\).*/\1/p') dBm"
        fi
        if [ "$level" -eq 0 ] && [ "$fails" -ge "$FAIL_LIMIT" ]; then
            log "reassociating"
            /sbin/wpa_cli -i "$IFACE" reassociate >/dev/null
            level=1
        elif [ "$level" -ge 1 ] && [ "$fails" -ge $((FAIL_LIMIT * 2)) ] \
                && [ $((now - last_bounce)) -ge "$BOUNCE_GAP_SECONDS" ]; then
            log "taking $IFACE down and up"
            ip link set "$IFACE" down
            sleep 3
            ip link set "$IFACE" up
            /sbin/iwconfig "$IFACE" power off 2>/dev/null
            last_bounce=$now
            level=2
        fi
    fi
    sleep "$CHECK_SECONDS"
done
