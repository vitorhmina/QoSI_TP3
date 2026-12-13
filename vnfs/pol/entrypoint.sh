#!/bin/bash
# Runs when CORE starts the policer container:
#   1. add the routes (in the background, it waits for CORE to create the interfaces)
#   2. turn the VNF on (rules + daemon)
#   3. run the container's command, which keeps it alive
touch /var/log/pol.log
# & = in the background; its output goes to the log
chain-routes >> /var/log/pol.log 2>&1 &
# wait for CORE to create the interface
(
  for i in $(seq 1 120); do ip link show eth1 > /dev/null 2>&1 && break; sleep 1; done
  sleep 2
  python3 /app/vnf.py on > /dev/null 2>&1 || echo "pol: failed to start" >> /var/log/pol.log
) &
# "$@" = the command the container was started with; exec makes it the main process
exec "$@"
