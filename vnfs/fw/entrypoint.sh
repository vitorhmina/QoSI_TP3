#!/bin/bash
touch /var/log/fw.log
chain-routes >> /var/log/fw.log 2>&1 &
python3 /app/vnf.py on > /dev/null 2>&1 || echo "fw: failed to start" >> /var/log/fw.log
exec "$@"
