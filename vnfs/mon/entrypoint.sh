#!/bin/bash
# Runs when CORE starts the monitor container:
#   1. add the routes (in the background, it waits for CORE to create the interfaces)
#   2. turn the VNF on (rules + daemon)
#   3. run the container's command, which keeps it alive
touch /var/log/mon.log
# & = in the background; its output goes to the log
chain-routes >> /var/log/mon.log 2>&1 &
# wait for CORE to create the interfaces
(
  for i in $(seq 1 120); do
    ip link show eth0 > /dev/null 2>&1 && ip link show eth1 > /dev/null 2>&1 && break
    sleep 1
  done
  sleep 2
  python3 /app/vnf.py on > /dev/null 2>&1 || echo "mon: failed to start" >> /var/log/mon.log
) &
# "$@" = the command the container was started with; exec makes it the main process
exec "$@"
