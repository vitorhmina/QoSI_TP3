#!/usr/bin/env python3
"""Monitor VNF: counts the traffic of each class after it leaves the policer.

It is the last VNF of the chain and changes nothing: it only counts. For each packet that
arrives from the policer it reads the DSCP (written by the classifier) and adds it to its class,
so we can see how much of each class really left the chain.

Two threads in the daemon:
  - capture(): reads a copy of every packet with a raw socket and counts packets and bytes
  - the main loop: every second turns the counts into Mbit/s, for the log, mon.csv and Prometheus

Usage: vnf.py on|off|status|metrics|logs
"""
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

LOGFILE = "/var/log/mon.log"
CSVFILE = "/var/log/mon.csv"  # one line per second, copied to results/ by the tests
IF = "eth0"  # the traffic coming in from the policer
PORT = 9100
DSCP = {46: "voip", 26: "video", 0: "bulk"}
CLASSES = ["voip", "video", "bulk", "other"]  # other = any other DSCP

# several threads write to the log, the lock stops their lines from getting mixed
log_lock = threading.Lock()


def emit(line):
    """Writes a line to the log file and to the container output (docker logs)."""
    with log_lock:
        with open(LOGFILE, "a") as f:
            f.write(line + "\n")
        try:
            # so it also shows up in docker logs
            with open("/proc/1/fd/1", "w") as out:
                out.write(line + "\n")
        except OSError:
            pass


def off():
    """Stops the daemon (the monitor has no rules to delete)."""
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    emit("mon: off")


def on():
    """Starts a new mon.csv with its header and starts the daemon."""
    off()
    time.sleep(0.5)
    header = ["time"]
    for c in CLASSES:
        header += [f"{c}_mbps", f"{c}_pkts"]
    with open(CSVFILE, "w") as f:
        f.write(",".join(header) + "\n")
    subprocess.Popen([sys.executable, "/app/vnf.py", "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    emit(f"mon: monitoring {IF}, csv {CSVFILE}, metrics on :{PORT}")


def capture(counts, lock):
    """Thread: counts packets and bytes per class, forever.

    A raw socket (AF_PACKET) gets a COPY of every frame on the interface, so the packets
    keep going to the next node and nothing is slowed down. Only 3 fields are read,
    straight from the bytes, which is much faster than Scapy:
      bytes 12-13  Ethernet type, 0x0800 = IPv4
      byte  15     ToS of the IP header (DSCP in the left 6 bits, ECN in the right 2)
      bytes 16-17  total length of the IP packet
    """
    # htons(3) = ETH_P_ALL, every protocol
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
    s.bind((IF, 0))
    while True:
        data, addr = s.recvfrom(65535)  # one frame (bytes) and info about it
        # only IPv4 packets coming in (packet type 0); the socket also sees the ones going out,
        # and they would be counted twice
        if addr[2] != 0 or len(data) < 34 or data[12:14] != b"\x08\x00":
            continue
        tos = data[15]
        length = struct.unpack("!H", data[16:18])[0]  # 2 bytes -> one number (network byte order)
        cls = DSCP.get(tos >> 2, "other")  # >> 2 drops the 2 ECN bits: 0xb8 >> 2 = 46
        with lock:  # the main loop reads counts at the same time
            counts[cls][0] += 1
            counts[cls][1] += length


def daemon():
    """The background process started by on(): starts capture() and writes the numbers every second."""
    from prometheus_client import Counter, Gauge, start_http_server
    # Counter = only goes up (Grafana uses rate() on it), Gauge = a value that can go up and down
    packets = Counter("qosi_packets", "Packets seen after the chain", ["traffic_class"])
    total_bytes = Counter("qosi_bytes", "Bytes seen after the chain", ["traffic_class"])
    rate = Gauge("qosi_rate_mbps", "Rate over the last second", ["traffic_class"])
    # after a restart the old process can still be using the port
    for _ in range(20):
        try:
            start_http_server(PORT)
            break
        except OSError:
            time.sleep(0.5)

    counts = {c: [0, 0] for c in CLASSES}  # {class: [packets, bytes]} since the start
    lock = threading.Lock()
    threading.Thread(target=capture, args=(counts, lock), daemon=True).start()
    emit("mon: sampler started")

    prev = {c: [0, 0] for c in CLASSES}
    while True:
        time.sleep(1)
        with lock:
            now = {c: list(v) for c, v in counts.items()}  # a copy, so capture() can go on
        row = [f"{time.time():.0f}"]
        for c in CLASSES:
            # this second = now - one second ago
            new_packets = now[c][0] - prev[c][0]
            new_bytes = now[c][1] - prev[c][1]
            mbps = new_bytes * 8 / 1e6  # bytes in 1 s -> Mbit/s
            packets.labels(c).inc(new_packets)
            total_bytes.labels(c).inc(new_bytes)
            rate.labels(c).set(mbps)
            row += [f"{mbps:.3f}", str(new_packets)]
            if new_packets:
                # e.g. "10:42:01 voip    0.080 Mbit/s  50 pkts"
                emit(f"{time.strftime('%H:%M:%S')} {c:5} {mbps:7.3f} Mbit/s  {new_packets} pkts")
        with open(CSVFILE, "a") as f:
            f.write(",".join(row) + "\n")
        prev = now


def metrics():
    """Prints the qosi_ metrics, read from its own page (to check them without Grafana)."""
    body = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3).read().decode()
    for line in body.splitlines():
        if line.startswith("qosi_"):
            print(line)


def status():
    """Shows the last 5 lines of mon.csv and the metrics."""
    print(f"--- {CSVFILE} (last 5 rows)", flush=True)
    subprocess.run(["tail", "-n", "5", CSVFILE])
    print("--- metrics")
    try:
        metrics()
    except OSError as e:
        print("metrics endpoint not reachable:", e)


def logs():
    """Shows the last 20 log lines and keeps following the file."""
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "metrics": metrics,
            "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|metrics|logs")
    cmds[sys.argv[1]]()
