#!/usr/bin/env python3
"""Measures latency, jitter and loss live, so Grafana can show them.

The other test scripts start this by themselves. To run it alone:
  sudo python3 tests/latency.py (Ctrl+C to stop)

Three threads:
  - a small web page on port 9101 that Prometheus reads every second
  - watch_voip(): a light RTP call (10 packets/s) from c-voip -> VoIP latency, jitter and loss
  - watch_video(): reads the per-second reports of the iperf3 video server -> video jitter and loss
"""
import atexit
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
SRV_VOIP = "10.0.20.10"
RTP = os.path.join(ROOT, "tests", "rtp.py")
VIDEO_LOG = "/tmp/qosi_video.log"  # output of the iperf3 server that receives the video
NAN = float("nan")

# 10 packets per second, so these are 2 and 10 seconds
REPLY_WAIT = 20
LOSS_WINDOW = 100

session = None
# the latest values, shown on the page as qosi_<name> <value>; NaN = no data
values = {
    "voip_latency_ms": NAN, "voip_jitter_ms": NAN, "voip_loss_percent": NAN,
    "video_jitter_ms": NAN, "video_loss_percent": NAN,
}


class Handler(BaseHTTPRequestHandler):
    """Prometheus reads the values from here."""

    def do_GET(self):
        # answer every request with the values, in the Prometheus text format
        body = "".join(f"qosi_{name} {value}\n" for name, value in values.items())
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


def average(numbers):
    return sum(numbers) / len(numbers) if numbers else NAN


def jitter(rtts):
    """Mean difference between consecutive RTTs, e.g. 21, 22, 21 -> 1 ms."""
    return average([abs(a - b) for a, b in zip(rtts, rtts[1:])])


def loss_percent(last_seq, received):
    """% of the last 100 packets with no reply (the 20 newest are left out)."""
    # the most recent packets don't count, their reply can still be on the way
    end = last_seq - REPLY_WAIT
    sent = range(max(1, end - LOSS_WINDOW + 1), end + 1)
    if not sent:
        return NAN
    return 100 * sum(seq not in received for seq in sent) / len(sent)


def start_rtp_server():
    """Starts rtp.py server on srv-voip."""
    # it exits by itself if there's already one running
    subprocess.Popen(["vcmd", "-c", f"{session}/srv-voip", "--", "python3", RTP, "server"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def read_ping(output):
    """Updates the VoIP values every second."""
    rtts = []
    received = set()
    last_seq = 0
    last_update = time.monotonic()
    for line in output:
        seq = re.search(r"(?:icmp_)?seq=(\d+)", line)
        if not seq:
            continue
        seq = int(seq[1])
        last_seq = max(last_seq, seq)

        rtt = re.search(r"time=([\d.]+) ms", line)
        if rtt:
            received.add(seq)
            if float(rtt[1]) > 0:
                rtts.append(float(rtt[1]))

        if time.monotonic() - last_update >= 1:
            if not rtts:
                # the other test scripts stop the server when they finish
                start_rtp_server()
            values["voip_latency_ms"] = average(rtts)
            values["voip_jitter_ms"] = jitter(rtts)
            values["voip_loss_percent"] = loss_percent(last_seq, received)
            rtts = []
            last_update = time.monotonic()


def watch_voip():
    """Thread: runs a light RTP call and gives its output to read_ping(); starts again if it ends."""
    global session
    while True:
        session = qosi.find_session()
        start_rtp_server()
        time.sleep(0.5)
        # a separate RTP stream, 10 packets per second; -O also prints the packets with no reply
        ping = subprocess.Popen(["vcmd", "-c", f"{session}/c-voip", "--",
                                 "python3", RTP, "client", SRV_VOIP, "-O", "-i", "0.1", "-c", "6000"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        read_ping(ping.stdout)
        for name in values:
            if name.startswith("voip"):
                values[name] = NAN
        time.sleep(1)


def stop_ping():
    """Stops our RTP call when the program ends."""
    if session:
        subprocess.run(["vcmd", "-c", f"{session}/c-voip", "--", "pkill", "-f", "rtp.py client .* -O"],
                       capture_output=True)


def read_iperf(line):
    """Returns the jitter and loss of a line like "... 0.032 ms  3/690 (0.43%)"."""
    m = re.search(r"([\d.]+) ms\s+(-?\d+)/(\d+) \(", line)
    if not m or "receiver" in line or int(m[3]) == 0:
        return None
    return float(m[1]), max(0, 100 * int(m[2]) / int(m[3]))


def watch_video():
    """Thread: every second reads the new lines of the iperf3 video server log."""
    position = os.path.getsize(VIDEO_LOG) if os.path.exists(VIDEO_LOG) else 0
    idle = 0
    while True:
        time.sleep(1)
        lines = []
        if os.path.exists(VIDEO_LOG):
            if os.path.getsize(VIDEO_LOG) < position:
                position = 0  # the server restarted
            with open(VIDEO_LOG) as f:
                f.seek(position)  # continue where we stopped last time
                lines = f.read().splitlines()
                position = f.tell()

        reports = [r for r in map(read_iperf, lines) if r]
        if reports:
            values["video_jitter_ms"], values["video_loss_percent"] = reports[-1]
            idle = 0
        else:
            idle += 1
        if idle >= 3:  # no video for 3 s: show "no data" in Grafana
            values["video_jitter_ms"] = values["video_loss_percent"] = NAN


def start():
    """Measures in the background. Returns False if another script is already doing it."""
    try:
        server = HTTPServer(("", PORT), Handler)
    except OSError:
        return False
    for target in (server.serve_forever, watch_voip, watch_video):
        threading.Thread(target=target, daemon=True).start()
    atexit.register(stop_ping)
    return True


def main():
    """Runs it alone and prints the values every second (the other scripts call start())."""
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")
    qosi.find_session()
    if not start():
        sys.exit("Already running.")
    try:
        while True:
            time.sleep(1)
            print("  ".join(f"{name} {value:.1f}" for name, value in values.items()), flush=True)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
