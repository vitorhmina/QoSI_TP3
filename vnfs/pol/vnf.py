#!/usr/bin/env python3
"""Policer VNF: limits and prioritises each class with HTB.

Usage: vnf.py on|off|status|logs
Set BULK_CEIL (5mbit or more) to limit bulk traffic harder.

How it works:
  - tc (traffic control) sets up the queues of the packets that LEAVE an interface.
    The traffic leaves this VNF on eth1 (towards the monitor), so the queues are there.
  - HTB (Hierarchical Token Bucket) is a tree of token buckets. Each class has:
      rate  speed it always gets (guaranteed)
      ceil  maximum speed, borrowing what the other classes don't use
      prio  who is served first and borrows first (0 = most important)
    HTB first gives each class its rate, then lends what is left by priority.
  - the class of a packet comes from the DSCP written by the classifier.

The tree built by on():
  eth1
  └─ 1:  HTB root (packets that match no filter go to class 30)
     └─ 1:1  parent class: 19 Mbit/s in total
        ├─ 1:10 voip   rate 1   ceil 19  prio 0  -> pfifo queue, at most 50 packets
        ├─ 1:20 video  rate 13  ceil 19  prio 1  -> pfifo queue, at most 200 packets
        └─ 1:30 bulk   rate 5   ceil 19  prio 2  -> fq_codel queue
  filters: DSCP EF (0xb8) -> 1:10, DSCP AF31 (0x68) -> 1:20, anything else -> 1:30
"""
import os
import re
import subprocess
import sys
import time

LOGFILE = "/var/log/pol.log"
METRICS_PORT = 9100
IF = "eth1"
# a bit less than the 20 Mbit/s link, so the queue builds up here, where we choose the order,
# and not in the next router, which knows nothing about classes
TOTAL = "19mbit"
BULK_CEIL = os.environ.get("BULK_CEIL", TOTAL)

# name, class id, tos byte, rate, ceil, priority, queue
# the rate is served before the priority, so video needs a bigger one than bulk
# rates: 1 + 13 + 5 = 19, so all the guarantees fit at the same time
#   voip 1 Mbit/s: a G.711 call uses about 80 kbit/s, so this is enough for ~12 calls
#   video 13 Mbit/s: the test video is 8 Mbit/s (up to 16 in the load tests)
#   bulk 5 Mbit/s: about 25 % of the link, as Cisco recommends for best effort, so it never starves
# tos byte = DSCP x 4 (the DSCP is the left 6 bits of the byte): 46 x 4 = 0xb8, 26 x 4 = 0x68
# queues: voip has a short one, a late voice packet is useless; fq_codel shares bulk fairly
# between its connections and drops early when packets wait too long, so TCP slows down
CLASSES = [
    ("voip", 10, "0xb8", "1mbit", TOTAL, 0, ["pfifo", "limit", "50"]),
    ("video", 20, "0x68", "13mbit", TOTAL, 1, ["pfifo", "limit", "200"]),
    ("bulk", 30, None, "5mbit", BULK_CEIL, 2, ["fq_codel"]),
]


def emit(line):
    """Writes a line to the log file and to the container output (docker logs)."""
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")
    try:
        # so it also shows up in docker logs
        with open("/proc/1/fd/1", "w") as out:
            out.write(line + "\n")
    except OSError:
        pass


def tc(*args, check=True):
    """Runs one tc command and returns its output."""
    return subprocess.run(["tc", *args], check=check, capture_output=True, text=True)


def off():
    """Deletes the HTB tree: eth1 goes back to Linux's normal single queue."""
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    tc("qdisc", "del", "dev", IF, "root", check=False)  # check=False: no error if there is no tree
    emit("pol: off")


def on():
    """Builds the HTB tree (see the top of the file) and starts the daemon."""
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()  # start from a clean state
    # the root: an HTB queue called 1: on eth1
    # bulk has no filter, it's the default class
    tc("qdisc", "add", "dev", IF, "root", "handle", "1:", "htb", "default", "30")
    # the parent class 1:1, 19 Mbit/s in total; the classes below borrow from each other through it
    tc("class", "add", "dev", IF, "parent", "1:", "classid", "1:1", "htb", "rate", TOTAL, "ceil", TOTAL)
    for _, cid, tos, rate, ceil, prio, queue in CLASSES:
        # the class, e.g. 1:10 htb rate 1mbit ceil 19mbit prio 0
        tc("class", "add", "dev", IF, "parent", "1:1", "classid", f"1:{cid}",
           "htb", "rate", rate, "ceil", ceil, "prio", str(prio))
        # its queue, e.g. pfifo limit 50
        tc("qdisc", "add", "dev", IF, "parent", f"1:{cid}", "handle", f"{cid}:", *queue)
        if tos:
            # the filter that sends packets to this class: "ToS byte, with mask 0xfc, equals tos"
            # (0xfc = 11111100 ignores the 2 ECN bits and keeps only the 6 bits of the DSCP)
            tc("filter", "add", "dev", IF, "parent", "1:", "protocol", "ip", "prio", "1",
               "u32", "match", "ip", "dsfield", tos, "0xfc", "flowid", f"1:{cid}")
    # start this same file again as "vnf.py daemon", in the background (log + metrics)
    subprocess.Popen([sys.executable, "/app/vnf.py", "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    emit(f"pol: shaping {IF} to {TOTAL} (voip prio 0, video prio 1, bulk prio 2, bulk ceil {BULK_CEIL})")


def read_stats():
    """Returns {class id: [bytes sent, drops, packets in queue]}."""
    # "tc -s" prints the counters of each queue, e.g.:
    #   qdisc pfifo 10: parent 1:10 limit 50p
    #    Sent 123456 bytes 789 pkt (dropped 0, overlimits 0 requeues 0)
    #    backlog 0b 0p requeues 0
    out = tc("-s", "qdisc", "show", "dev", IF, check=False).stdout
    stats = {}
    cid = None
    for line in out.splitlines():
        # which class this queue belongs to (parent 1:10 -> 10)
        m = re.match(r"qdisc \S+ [0-9a-f]+: parent 1:(\d+)", line)
        if m:
            cid = int(m.group(1))
            continue
        # bytes sent and packets dropped
        m = re.search(r"Sent (\d+) bytes \d+ pkt \(dropped (\d+)", line)
        if m and cid:
            stats[cid] = [int(m.group(1)), int(m.group(2)), 0]
        # packets waiting in the queue right now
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
    """Prometheus calls collect() every time it reads the metrics (every second)."""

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
    """Starts a small web server on port 9100 with the metrics for Prometheus."""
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
    """The background process started by on(): every second, logs what each class sent and dropped."""
    serve_metrics(Metrics())
    emit("pol: logger started")
    prev = read_stats()
    while True:
        time.sleep(1)
        now = read_stats()
        for name, cid, *_ in CLASSES:
            if cid not in now or cid not in prev:
                continue
            # the counters only go up, so this second = now - one second ago
            sent = now[cid][0] - prev[cid][0]
            drops = now[cid][1] - prev[cid][1]
            # e.g. "10:42:01 voip    0.08 Mbit/s  drops +0 (total 0)  backlog 0p"
            if sent > 0 or drops > 0:
                emit(f"{time.strftime('%H:%M:%S')} {name:5} {sent * 8 / 1e6:6.2f} Mbit/s  "
                     f"drops +{drops} (total {now[cid][1]})  backlog {now[cid][2]}p")
        prev = now


def logs():
    """Shows the last 20 log lines and keeps following the file."""
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def status():
    """Shows the classes with their counters, and the filters."""
    subprocess.run(["tc", "-s", "class", "show", "dev", IF])
    subprocess.run(["tc", "filter", "show", "dev", IF])


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|logs")
    cmds[sys.argv[1]]()
