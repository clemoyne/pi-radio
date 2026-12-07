#!/bin/sh
# Run each minute by netwatch.timer. The RTL8188CUS dongle (rtl8192cu) sometimes stops passing traffic while
# the system carries on, which systemd's hardware watchdog can't see. If the router stops answering:
# after 2 minutes reload the driver, after 6 reload it again, after 10 reboot (not within 15 minutes of boot).
# Reconnecting with nmcli never helped: once the dongle goes deaf it can't see the router, and only a reload brings it back.
set -u
state=/run/netwatch/fails
mkdir -p /run/netwatch
gateway=$(ip route show default | awk '{print $3; exit}')

if [ -n "$gateway" ] && ping -c 3 -W 2 -q "$gateway" >/dev/null 2>&1; then
  if [ -s "$state" ] && [ "$(cat "$state")" -gt 0 ]; then
    echo "router answering again after $(cat "$state") minutes"
  fi
  echo 0 > "$state"
  exit 0
fi

fails=$(( $(cat "$state" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$state"
echo "router ${gateway:-(no default route)} not answering for $fails minutes"

case "$fails" in
  2|6)
    echo "reloading the rtl8192cu driver"
    modprobe -r rtl8192cu && sleep 2 && modprobe rtl8192cu
    ;;
esac

if [ "$fails" -ge 10 ]; then
  if [ "$(cut -d. -f1 /proc/uptime)" -ge 900 ]; then
    echo "rebooting"
    systemctl reboot
  fi
fi
