#!/bin/bash
touch /var/log/cls.log
chain-routes >> /var/log/cls.log 2>&1 &
python3 /app/vnf.py on > /dev/null 2>&1 || echo "cls: failed to start" >> /var/log/cls.log
exec "$@"
