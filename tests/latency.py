#!/usr/bin/env python3
"""Measures the VoIP latency, jitter and loss live, so Grafana can show them.

Usage: sudo python3 tests/latency.py (Ctrl+C to stop)
"""
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))
import qosi

PORT = 9101
SERVER = "10.0.20.10"
NAN = float("nan")

# 10 pings per second, so these are 2 and 10 seconds
REPLY_WAIT = 20
LOSS_WINDOW = 100

values = {"latency_ms": NAN, "jitter_ms": NAN, "loss_percent": NAN}


class Handler(BaseHTTPRequestHandler):
    """Prometheus reads the values from here."""

    def do_GET(self):
        body = "".join(f"qosi_voip_{name} {value}\n" for name, value in values.items())
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def average(numbers):
    return sum(numbers) / len(numbers) if numbers else NAN


def loss_percent(last_seq, received):
    # the most recent pings don't count, their reply can still be on the way
    end = last_seq - REPLY_WAIT
    sent = range(max(1, end - LOSS_WINDOW + 1), end + 1)
    if not sent:
        return NAN
    return 100 * sum(seq not in received for seq in sent) / len(sent)


def measure(ping_output):
    """Reads the ping output and updates the values every second."""
    rtts = []
    received = set()
    last_seq = 0
    last_update = time.monotonic()
    for line in ping_output:
        seq = re.search(r"icmp_seq=(\d+)", line)
        if not seq:
            continue
        seq = int(seq[1])
        last_seq = max(last_seq, seq)

        rtt = re.search(r"time=([\d.]+) ms", line)
        if rtt:
            received.add(seq)
            # ping says 0 when the clock of the machine goes back
            if float(rtt[1]) > 0:
                rtts.append(float(rtt[1]))

        if time.monotonic() - last_update >= 1:
            values["latency_ms"] = average(rtts)
            values["jitter_ms"] = average([abs(a - b) for a, b in zip(rtts, rtts[1:])])
            values["loss_percent"] = loss_percent(last_seq, received)
            print(f"latency {values['latency_ms']:6.1f} ms   jitter {values['jitter_ms']:5.1f} ms   "
                  f"loss {values['loss_percent']:5.1f}%", flush=True)
            rtts = []
            last_update = time.monotonic()


def main():
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")
    server = HTTPServer(("", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while True:
            qosi.SESSION = qosi.find_session()
            # -O also prints the pings that got no reply
            ping = subprocess.Popen(["vcmd", "-c", f"{qosi.SESSION}/c-voip", "--",
                                     "ping", "-O", "-i", "0.1", "-s", "172", "-c", "6000", SERVER],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            measure(ping.stdout)
            for name in values:
                values[name] = NAN
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        subprocess.run(["vcmd", "-c", f"{qosi.SESSION}/c-voip", "--", "pkill", "-f", "ping -O"],
                       capture_output=True)


if __name__ == "__main__":
    main()
