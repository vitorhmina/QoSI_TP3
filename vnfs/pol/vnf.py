#!/usr/bin/env python3
"""Policer VNF: limits and prioritises each class with HTB.

Usage: vnf.py on|off|status|logs
Set BULK_CEIL (5mbit or more) to limit bulk traffic harder.
"""
import os
import re
import subprocess
import sys
import time

LOGFILE = "/var/log/pol.log"
METRICS_PORT = 9100
IF = "eth1"
TOTAL = "19mbit"  # a bit less than the 20 Mbit/s link, so the queue builds up here
BULK_CEIL = os.environ.get("BULK_CEIL", TOTAL)

# name, class id, tos byte, rate, ceil, priority, queue
# the rate is served before the priority, so video needs a bigger one than bulk
CLASSES = [
    ("voip", 10, "0xb8", "1mbit", TOTAL, 0, ["pfifo", "limit", "50"]),
    ("video", 20, "0x68", "13mbit", TOTAL, 1, ["pfifo", "limit", "200"]),
    ("bulk", 30, None, "5mbit", BULK_CEIL, 2, ["fq_codel"]),
]


def emit(line):
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")
    try:
        # so it also shows up in docker logs
        with open("/proc/1/fd/1", "w") as out:
            out.write(line + "\n")
    except OSError:
        pass


def tc(*args, check=True):
    return subprocess.run(["tc", *args], check=check, capture_output=True, text=True)


def off():
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    tc("qdisc", "del", "dev", IF, "root", check=False)
    emit("pol: off")


def on():
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()
    # bulk has no filter, it's the default class
    tc("qdisc", "add", "dev", IF, "root", "handle", "1:", "htb", "default", "30")
    tc("class", "add", "dev", IF, "parent", "1:", "classid", "1:1", "htb", "rate", TOTAL, "ceil", TOTAL)
    for _, cid, tos, rate, ceil, prio, queue in CLASSES:
        tc("class", "add", "dev", IF, "parent", "1:1", "classid", f"1:{cid}",
           "htb", "rate", rate, "ceil", ceil, "prio", str(prio))
        tc("qdisc", "add", "dev", IF, "parent", f"1:{cid}", "handle", f"{cid}:", *queue)
        if tos:
            tc("filter", "add", "dev", IF, "parent", "1:", "protocol", "ip", "prio", "1",
               "u32", "match", "ip", "dsfield", tos, "0xfc", "flowid", f"1:{cid}")
    subprocess.Popen([sys.executable, "/app/vnf.py", "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    emit(f"pol: shaping {IF} to {TOTAL} (voip prio 0, video prio 1, bulk prio 2, bulk ceil {BULK_CEIL})")


def read_stats():
    """Returns {class id: [bytes sent, drops, packets in queue]}."""
    out = tc("-s", "qdisc", "show", "dev", IF, check=False).stdout
    stats = {}
    cid = None
    for line in out.splitlines():
        m = re.match(r"qdisc \S+ [0-9a-f]+: parent 1:(\d+)", line)
        if m:
            cid = int(m.group(1))
            continue
        m = re.search(r"Sent (\d+) bytes \d+ pkt \(dropped (\d+)", line)
        if m and cid:
            stats[cid] = [int(m.group(1)), int(m.group(2)), 0]
        m = re.search(r"backlog \d+b (\d+)p", line)
        if m and cid in stats:
            stats[cid][2] = int(m.group(1))
            cid = None
    return stats


def to_bps(rate):
    """19mbit -> 19000000"""
    m = re.match(r"([\d.]+)\s*([kmg]?)", rate.lower())
    units = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}
    return float(m.group(1)) * units[m.group(2)]


class Metrics:
    def collect(self):
        from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
        label = ["traffic_class"]
        sent = CounterMetricFamily("qosi_pol_sent_bytes", "Bytes sent per class", labels=label)
        drops = CounterMetricFamily("qosi_pol_dropped_packets", "Packets dropped per class", labels=label)
        backlog = GaugeMetricFamily("qosi_pol_backlog_packets", "Packets waiting in the class queue",
                                    labels=label)
        rates = GaugeMetricFamily("qosi_pol_rate_bps", "Guaranteed rate per class", labels=label)
        ceils = GaugeMetricFamily("qosi_pol_ceil_bps", "Maximum rate per class", labels=label)

        stats = read_stats()
        for name, cid, _, rate, ceil, _, _ in CLASSES:
            rates.add_metric([name], to_bps(rate))
            ceils.add_metric([name], to_bps(ceil))
            if cid in stats:
                sent.add_metric([name], stats[cid][0])
                drops.add_metric([name], stats[cid][1])
                backlog.add_metric([name], stats[cid][2])
        return [sent, drops, backlog, rates, ceils]


def serve_metrics(collector):
    from prometheus_client import REGISTRY, start_http_server
    REGISTRY.register(collector)
    # after a restart the old process can still be using the port
    for _ in range(20):
        try:
            start_http_server(METRICS_PORT)
            return
        except OSError:
            time.sleep(0.5)


def daemon():
    serve_metrics(Metrics())
    emit("pol: logger started")
    prev = read_stats()
    while True:
        time.sleep(1)
        now = read_stats()
        for name, cid, *_ in CLASSES:
            if cid not in now or cid not in prev:
                continue
            sent = now[cid][0] - prev[cid][0]
            drops = now[cid][1] - prev[cid][1]
            if sent > 0 or drops > 0:
                emit(f"{time.strftime('%H:%M:%S')} {name:5} {sent * 8 / 1e6:6.2f} Mbit/s  "
                     f"drops +{drops} (total {now[cid][1]})  backlog {now[cid][2]}p")
        prev = now


def logs():
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def status():
    subprocess.run(["tc", "-s", "class", "show", "dev", IF])
    subprocess.run(["tc", "filter", "show", "dev", IF])


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|logs")
    cmds[sys.argv[1]]()
