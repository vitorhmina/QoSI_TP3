#!/usr/bin/env python3
"""Firewall VNF: only lets through the traffic in ALLOW.

Usage: vnf.py on|off|status|logs
"""
import subprocess
import sys
import threading
import time

VOIP_C, VIDEO_C, BULK_C = "10.0.1.10", "10.0.1.20", "10.0.1.30"
VOIP_S, VIDEO_S, BULK_S = "10.0.20.10", "10.0.20.20", "10.0.20.30"
PORT = "5301"
RTP_PORTS = "16384:32767"  # usual RTP range, where real calls send their audio
LOGFILE = "/var/log/fw.log"
METRICS_PORT = 9100

# name, source, destination, protocol, port
ALLOW = [
    ("voip-rtp", VOIP_C, VOIP_S, "udp", RTP_PORTS),
    ("voip-ping", VOIP_C, VOIP_S, "icmp", None),
    ("video-udp", VIDEO_C, VIDEO_S, "udp", PORT),
    ("video-tcp", VIDEO_C, VIDEO_S, "tcp", PORT),
    ("bulk", BULK_C, BULK_S, "tcp", PORT),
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


def ipt(*args):
    subprocess.run(["iptables", *args], check=True)


def off():
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    subprocess.run(["pkill", "tcpdump"], capture_output=True)
    ipt("-F", "FORWARD")
    ipt("-P", "FORWARD", "ACCEPT")
    emit("fw: off")


def on():
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()
    ipt("-A", "FORWARD", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT")
    for _, src, dst, proto, port in ALLOW:
        match = ["-s", src, "-d", dst, "-p", proto]
        if port:
            match += ["--dport", port]
        # log group 2 = accepted flows, group 1 = drops
        ipt("-A", "FORWARD", *match, "-m", "conntrack", "--ctstate", "NEW",
            "-j", "NFLOG", "--nflog-group", "2")
        ipt("-A", "FORWARD", *match, "-j", "ACCEPT")
    ipt("-A", "FORWARD", "-m", "limit", "--limit", "20/second", "--limit-burst", "50",
        "-j", "NFLOG", "--nflog-group", "1")
    ipt("-A", "FORWARD", "-j", "DROP")
    subprocess.Popen([sys.executable, "/app/vnf.py", "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    emit("fw: whitelist active")


def watch(group, label):
    p = subprocess.Popen(["tcpdump", "-l", "-n", "-tttt", "-i", f"nflog:{group}"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    for line in p.stdout:
        line = line.strip()
        if line and "listening on" not in line:
            emit(f"{label:5} {line}")


def counters():
    """Returns allowed packets, dropped packets and new flows per rule."""
    out = subprocess.run(["iptables", "-L", "FORWARD", "-n", "-v", "-x"],
                         capture_output=True, text=True).stdout
    allowed = 0
    dropped = 0
    new_flows = []
    for line in out.splitlines()[2:]:
        fields = line.split()
        if len(fields) < 3:
            continue
        packets, target = int(fields[0]), fields[2]
        if target == "ACCEPT":
            allowed += packets
        elif target == "DROP":
            dropped += packets
        elif target == "NFLOG" and "nflog-group 2" in line:
            new_flows.append(packets)
    return allowed, dropped, new_flows


class Metrics:
    def collect(self):
        from prometheus_client.core import CounterMetricFamily
        allowed, dropped, new_flows = counters()

        packets = CounterMetricFamily("qosi_fw_packets", "Packets through the firewall",
                                      labels=["verdict"])
        packets.add_metric(["allowed"], allowed)
        packets.add_metric(["dropped"], dropped)
        yield packets

        flows = CounterMetricFamily("qosi_fw_new_flows", "New flows accepted, per allowed service",
                                    labels=["service"])
        for rule, n in zip(ALLOW, new_flows):
            flows.add_metric([rule[0]], n)
        yield flows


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
    emit("fw: logger started")
    threading.Thread(target=watch, args=(1, "DROP"), daemon=True).start()
    threading.Thread(target=watch, args=(2, "ALLOW"), daemon=True).start()
    threading.Event().wait()


def logs():
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def status():
    subprocess.run(["iptables", "-L", "FORWARD", "-n", "-v", "-x", "--line-numbers"])


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|logs")
    cmds[sys.argv[1]]()
