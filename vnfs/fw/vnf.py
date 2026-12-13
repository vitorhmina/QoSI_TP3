#!/usr/bin/env python3
"""Firewall VNF: only lets through the traffic in ALLOW.

It is a stateful whitelist made with iptables (filter table, FORWARD chain):
packets of connections that were already accepted pass, new connections pass only
if they match a rule in ALLOW, and everything else is dropped.

Where things are kept:
  - the accepted connections: in the kernel, in the conntrack table (used by rule 1)
  - how many packets hit each rule: in the kernel, in the iptables counters (used by counters())
  - the ALLOW/DROP log lines: in /var/log/fw.log, written by the daemon below
NFLOG keeps nothing: it only copies a packet to a numbered group (a channel), and whoever
listens to that group (here tcpdump) gets the copy. If nobody listens, the copy is lost.

The rules, in order (the first one that matches decides):
  1. ESTABLISHED,RELATED -> ACCEPT    packets of connections already accepted
  2. allowed + NEW       -> NFLOG 2   copy the first packet of each allowed connection to the log
  3. allowed             -> ACCEPT
  4. anything else       -> NFLOG 1   copy it to the log (at most 20 per second)
  5. anything else       -> DROP

Two processes:
  - "vnf.py on" writes the rules and starts "vnf.py daemon", then ends
  - "vnf.py daemon" keeps running: it writes the log and serves the metrics for Prometheus

Usage: vnf.py on|off|status|logs
"""
import subprocess
import sys
import threading
import time

# clients (left side of the topology) and servers (right side)
VOIP_C, VIDEO_C, BULK_C = "10.0.1.10", "10.0.1.20", "10.0.1.30"
VOIP_S, VIDEO_S, BULK_S = "10.0.20.10", "10.0.20.20", "10.0.20.30"
PORT = "5301"  # iperf3 port used by the video and bulk tests
RTP_PORTS = "16384:32767"  # usual RTP range, where real calls send their audio
LOGFILE = "/var/log/fw.log"  # inside the container: docker exec vnf-fw cat /var/log/fw.log
METRICS_PORT = 9100  # Prometheus reads the metrics from here (control network)

# The whitelist. Each line is one service that is allowed.
# name, source, destination, protocol, port
# The attacker (10.0.1.66) is in no line, so all its traffic is dropped.
ALLOW = [
    ("voip-rtp", VOIP_C, VOIP_S, "udp", RTP_PORTS),   # the real RTP call (tests/rtp.py)
    ("voip-ping", VOIP_C, VOIP_S, "icmp", None),      # ping, used by the older tests
    ("video-udp", VIDEO_C, VIDEO_S, "udp", PORT),     # iperf3 video stream
    ("video-tcp", VIDEO_C, VIDEO_S, "tcp", PORT),     # iperf3 control connection of the video test
    ("bulk", BULK_C, BULK_S, "tcp", PORT),            # iperf3 TCP transfers
]


def emit(line):
    """Writes a line to the log file and to the container output (docker logs)."""
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")
    try:
        # /proc/1/fd/1 is the output of the container's main process,
        # so the line also shows up in docker logs
        with open("/proc/1/fd/1", "w") as out:
            out.write(line + "\n")
    except OSError:
        pass


def ipt(*args):
    """Runs one iptables command (filter table). check=True stops if it fails."""
    # e.g. ipt("-A", "FORWARD", "-j", "DROP") runs: iptables -A FORWARD -j DROP
    # FORWARD is the chain for packets that go THROUGH the VNF (in eth0, out eth1, or back)
    subprocess.run(["iptables", *args], check=True)


def off():
    """Turns the firewall off: everything passes."""
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)  # stop the logger/metrics process
    subprocess.run(["pkill", "tcpdump"], capture_output=True)              # stop the log readers
    ipt("-F", "FORWARD")            # -F = flush: delete all the rules
    ipt("-P", "FORWARD", "ACCEPT")  # -P = default policy: accept
    emit("fw: off")


def on():
    """Turns the firewall on: writes the rules and starts the daemon."""
    # the VNF is a router, so it must forward packets between eth0 and eth1
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()  # start from a clean state, so running "on" twice doesn't duplicate the rules

    # Rule 1 (stateful part): packets of a connection that was already accepted
    # (ESTABLISHED), or linked to one (RELATED, e.g. ICMP errors), pass right away.
    # conntrack is the kernel table that remembers the connections.
    # This is also what lets the replies of the servers come back.
    ipt("-A", "FORWARD", "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT")

    # Rules 2 and 3, once for each line of ALLOW
    for _, src, dst, proto, port in ALLOW:
        # e.g. -s 10.0.1.10 -d 10.0.20.10 -p udp --dport 16384:32767
        match = ["-s", src, "-d", dst, "-p", proto]
        if port:  # ping (icmp) has no port
            match += ["--dport", port]
        # Rule 2: the first packet of a new allowed connection is copied to NFLOG group 2,
        # so the daemon can log it (log group 2 = accepted flows, group 1 = drops).
        # NFLOG does not decide anything and keeps nothing, the packet goes on to the next rule.
        # NEW = only the first packet of the connection, the next ones hit rule 1 instead.
        ipt("-A", "FORWARD", *match, "-m", "conntrack", "--ctstate", "NEW",
            "-j", "NFLOG", "--nflog-group", "2")
        # Rule 3: accept it
        ipt("-A", "FORWARD", *match, "-j", "ACCEPT")

    # Rule 4: packets that reach this point are not allowed. Copy them to NFLOG group 1
    # to log them, at most 20 per second (bursts of up to 50) so an attack can't flood the log.
    ipt("-A", "FORWARD", "-m", "limit", "--limit", "20/second", "--limit-burst", "50",
        "-j", "NFLOG", "--nflog-group", "1")
    # Rule 5: drop everything else (the whitelist)
    ipt("-A", "FORWARD", "-j", "DROP")

    # Start this same file again as "vnf.py daemon", in the background and in its own session,
    # so it keeps running after "on" returns. The daemon writes the logs and serves the metrics.
    subprocess.Popen([sys.executable, "/app/vnf.py", "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    emit("fw: whitelist active")


def watch(group, label):
    """Reads the packets copied to one NFLOG group and writes them to the log."""
    # tcpdump can read an NFLOG group as if it was an interface (nflog:1, nflog:2)
    # -l: print each line right away, -n: don't resolve names, -tttt: date and time
    # stdout=PIPE lets Python read what tcpdump prints
    p = subprocess.Popen(["tcpdump", "-l", "-n", "-tttt", "-i", f"nflog:{group}"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    for line in p.stdout:  # one line per packet, forever
        line = line.strip()
        if line and "listening on" not in line:  # skip tcpdump's own start message
            emit(f"{label:5} {line}")             # e.g. "DROP  2026-12-05 10:00:01 IP 10.0.1.66 > ..."


def counters():
    """Returns allowed packets, dropped packets and new flows per rule."""
    # iptables counts the packets that hit each rule; -v shows the counters, -x the exact numbers
    out = subprocess.run(["iptables", "-L", "FORWARD", "-n", "-v", "-x"],
                         capture_output=True, text=True).stdout
    allowed = 0
    dropped = 0
    new_flows = []  # one number per line of ALLOW, in the same order
    for line in out.splitlines()[2:]:  # the first 2 lines are headers
        fields = line.split()
        if len(fields) < 3:
            continue
        packets, target = int(fields[0]), fields[2]  # 1st column = packets, 3rd = what the rule does
        if target == "ACCEPT":
            allowed += packets
        elif target == "DROP":
            dropped += packets
        elif target == "NFLOG" and "nflog-group 2" in line:
            new_flows.append(packets)  # how many new connections this service accepted
    return allowed, dropped, new_flows


class Metrics:
    """Prometheus calls collect() every time it reads the metrics (every second)."""

    def collect(self):
        from prometheus_client.core import CounterMetricFamily
        allowed, dropped, new_flows = counters()  # read the kernel counters now

        # Counter = a number that only goes up; Grafana uses rate() to turn it into packets/s
        # qosi_fw_packets{verdict="allowed"} and {verdict="dropped"}
        packets = CounterMetricFamily("qosi_fw_packets", "Packets through the firewall",
                                      labels=["verdict"])
        packets.add_metric(["allowed"], allowed)
        packets.add_metric(["dropped"], dropped)
        yield packets

        # qosi_fw_new_flows{service="voip-rtp"}, {service="bulk"}, ...
        flows = CounterMetricFamily("qosi_fw_new_flows", "New flows accepted, per allowed service",
                                    labels=["service"])
        for rule, n in zip(ALLOW, new_flows):
            flows.add_metric([rule[0]], n)  # rule[0] is the service name
        yield flows


def serve_metrics(collector):
    """Starts a small web server on port 9100 with the metrics for Prometheus."""
    from prometheus_client import REGISTRY, start_http_server
    REGISTRY.register(collector)  # from now on, every read of the page calls collector.collect()
    # after a restart the old process can still be using the port, so try for up to 10 s
    for _ in range(20):
        try:
            start_http_server(METRICS_PORT)
            return
        except OSError:
            time.sleep(0.5)


def daemon():
    """The background process started by on(): metrics + logs."""
    serve_metrics(Metrics())
    emit("fw: logger started")
    # two threads, one per NFLOG group (group 1 = drops, group 2 = new accepted connections), so drops and new accepted flows are logged at the same time
    threading.Thread(target=watch, args=(1, "DROP"), daemon=True).start()
    threading.Thread(target=watch, args=(2, "ALLOW"), daemon=True).start()
    threading.Event().wait()  # wait forever, the threads do the work


def logs():
    """Shows the last 20 log lines and keeps following the file."""
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def status():
    """Shows the rules with how many packets and bytes hit each one."""
    subprocess.run(["iptables", "-L", "FORWARD", "-n", "-v", "-x", "--line-numbers"])


if __name__ == "__main__":
    # "python3 vnf.py on" runs on(), "python3 vnf.py status" runs status(), and so on
    cmds = {"on": on, "off": off, "status": status, "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|logs")
    cmds[sys.argv[1]]()
