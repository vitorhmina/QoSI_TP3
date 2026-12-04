#!/usr/bin/env python3
"""Monitor VNF: counts the traffic of each class after it leaves the policer.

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
CSVFILE = "/var/log/mon.csv"
IF = "eth0"
PORT = 9100
DSCP = {46: "voip", 26: "video", 0: "bulk"}
CLASSES = ["voip", "video", "bulk", "other"]

log_lock = threading.Lock()


def emit(line):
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
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    emit("mon: off")


def on():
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
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
    s.bind((IF, 0))
    while True:
        data, addr = s.recvfrom(65535)
        # only IPv4 packets coming in (packet type 0)
        if addr[2] != 0 or len(data) < 34 or data[12:14] != b"\x08\x00":
            continue
        tos = data[15]
        length = struct.unpack("!H", data[16:18])[0]
        cls = DSCP.get(tos >> 2, "other")
        with lock:
            counts[cls][0] += 1
            counts[cls][1] += length


def daemon():
    from prometheus_client import Counter, Gauge, start_http_server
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

    counts = {c: [0, 0] for c in CLASSES}
    lock = threading.Lock()
    threading.Thread(target=capture, args=(counts, lock), daemon=True).start()
    emit("mon: sampler started")

    prev = {c: [0, 0] for c in CLASSES}
    while True:
        time.sleep(1)
        with lock:
            now = {c: list(v) for c, v in counts.items()}
        row = [f"{time.time():.0f}"]
        for c in CLASSES:
            new_packets = now[c][0] - prev[c][0]
            new_bytes = now[c][1] - prev[c][1]
            mbps = new_bytes * 8 / 1e6
            packets.labels(c).inc(new_packets)
            total_bytes.labels(c).inc(new_bytes)
            rate.labels(c).set(mbps)
            row += [f"{mbps:.3f}", str(new_packets)]
            if new_packets:
                emit(f"{time.strftime('%H:%M:%S')} {c:5} {mbps:7.3f} Mbit/s  {new_packets} pkts")
        with open(CSVFILE, "a") as f:
            f.write(",".join(row) + "\n")
        prev = now


def metrics():
    body = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/metrics", timeout=3).read().decode()
    for line in body.splitlines():
        if line.startswith("qosi_"):
            print(line)


def status():
    print(f"--- {CSVFILE} (last 5 rows)", flush=True)
    subprocess.run(["tail", "-n", "5", CSVFILE])
    print("--- metrics")
    try:
        metrics()
    except OSError as e:
        print("metrics endpoint not reachable:", e)


def logs():
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "metrics": metrics,
            "logs": logs, "daemon": daemon}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on|off|status|metrics|logs")
    cmds[sys.argv[1]]()
