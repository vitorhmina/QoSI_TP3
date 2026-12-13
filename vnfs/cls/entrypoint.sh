#!/bin/bash
# Runs when CORE starts the classifier container:
#   1. add the routes (in the background, it waits for CORE to create the interfaces)
#   2. turn the VNF on (rules + daemon)
#   3. run the container's command, which keeps it alive
touch /var/log/cls.log
# & = in the background; its output goes to the log
chain-routes >> /var/log/cls.log 2>&1 &
python3 /app/vnf.py on > /dev/null 2>&1 || echo "cls: failed to start" >> /var/log/cls.log
# "$@" = the command the container was started with; exec makes it the main process
exec "$@"
