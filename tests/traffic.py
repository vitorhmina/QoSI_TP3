#!/usr/bin/env python3
"""Generates random VoIP, video and bulk traffic.

The load changes between calm, normal, busy and storm. Use --seed to repeat the same traffic.

Usage: sudo python3 tests/traffic.py [--duration SECONDS] [--seed N] [--atk]
Without --duration it runs until Ctrl+C.

One thread per kind of traffic, all at the same time:
  phase_worker  picks a new phase every 15-45 s
  video_worker  iperf3 UDP streams (rate and length depend on the phase)
  bulk_worker   iperf3 TCP transfers (number of streams depends on the phase)
  voip_worker   a continuous RTP call (rtp.py), with a report every 20 s
  atk_worker    (--atk) pings from the attacker, which the firewall should block
Used to watch the system in Grafana and by tests/cls_accuracy.py.
"""
import argparse
import csv
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

import latency
import qosi

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RTP = os.path.join(ROOT, "tests", "rtp.py")
PORT = "5301"
SRV_VOIP, SRV_VIDEO, SRV_BULK = "10.0.20.10", "10.0.20.20", "10.0.20.30"

# weight: how often the phase is picked (normal 4x more often than storm)
# gap: seconds between streams, video: Mbit/s, streams/cap: number of TCP streams and their limit
PHASES = {
    "calm": {"weight": 2, "gap": (6, 20), "video": [1, 2, 4], "video_time": (5, 12),
             "streams": [1], "cap": ["2M", "4M"], "bulk_time": (5, 15)},
    "normal": {"weight": 4, "gap": (2, 8), "video": [2, 4, 8], "video_time": (6, 15),
               "streams": [1, 2, 3], "cap": [None, "8M"], "bulk_time": (8, 20)},
    "busy": {"weight": 3, "gap": (0, 3), "video": [6, 8, 10], "video_time": (8, 20),
             "streams": [2, 4], "cap": [None], "bulk_time": (10, 30)},
    "storm": {"weight": 1, "gap": (0, 1), "video": [8, 10], "video_time": (10, 25),
              "streams": [4, 6, 8], "cap": [None], "bulk_time": (15, 40)},
}

session = None
phase = "normal"
start_time = time.time()
events = []
lock = threading.Lock()
stop = threading.Event()


def node(name, *cmd, timeout=None):
    """Runs a command inside a CORE node (vcmd) and waits for it."""
    # start_new_session so Ctrl+C doesn't kill the streams that are still running
    return subprocess.run(["vcmd", "-c", f"{session}/{name}", "--", *cmd], capture_output=True,
                          text=True, timeout=timeout, start_new_session=True)


def log(msg):
    """Prints a line with the seconds since the start, e.g. "[ 12.3s] STARTING video ..."."""
    with lock:
        print(f"[{time.time() - start_time:6.1f}s] {msg}", flush=True)


def add_event(kind, params, mbps="", detail=""):
    """Keeps an event for events.csv."""
    with lock:
        events.append({"t": round(time.time() - start_time, 1), "class": kind, "params": params,
                       "mbps": mbps, "detail": detail})


def record(kind, params, mbps="", detail="", verb="ENDED"):
    """Keeps an event and prints it."""
    add_event(kind, params, mbps, detail)
    speed = f"{mbps} Mbit/s " if mbps != "" else ""
    log(f"{verb:8} {kind:5} {speed}{detail}".rstrip())


def wait_gap(rng, deadline):
    """Waits before the next stream. Returns False when it's time to stop."""
    gap = rng.uniform(*PHASES[phase]["gap"])
    stop.wait(min(gap, max(0, deadline - time.time())))
    return not stop.is_set() and deadline - time.time() > 3


def phase_worker(rng, deadline):
    """Thread: picks a phase at random (by weight) every 15-45 s."""
    global phase
    names = list(PHASES)
    weights = [PHASES[n]["weight"] for n in names]
    while not stop.is_set() and deadline - time.time() > 1:
        phase = rng.choices(names, weights)[0]
        length = rng.randint(15, 45)
        log(f"PHASE    {phase} (~{length}s)")
        add_event("phase", phase)
        stop.wait(length)


def video_worker(rng, deadline):
    """Thread: wait, then an iperf3 UDP stream with a rate and length from the phase, again and again."""
    while wait_gap(rng, deadline):
        p = PHASES[phase]
        duration = int(min(rng.randint(*p["video_time"]), deadline - time.time()))
        rate = round(rng.choice(p["video"]) * rng.uniform(0.7, 1.3), 1)
        params = f"UDP {rate}M for {duration}s"
        log(f"STARTING video  UDP {rate} Mbit/s for {duration}s")
        try:
            r = node("c-video", "iperf3", "-c", SRV_VIDEO, "-p", PORT, "-u", "-b", f"{rate}M",
                     "-t", str(duration), "-J", timeout=duration + 20)
            # -J makes iperf3 answer in JSON, easy to read
            s = json.loads(r.stdout)["end"]["sum"]
            record("video", params, round(s["bits_per_second"] / 1e6, 2),
                   f"loss {s['lost_percent']:.2f}% jitter {s['jitter_ms']:.2f}ms")
        except Exception as e:
            record("video", params, detail=f"FAILED ({type(e).__name__})")


def bulk_worker(rng, deadline):
    """Thread: wait, then iperf3 TCP with a number of streams (-P) and maybe a limit (-b) from the phase."""
    while wait_gap(rng, deadline):
        p = PHASES[phase]
        duration = int(min(rng.randint(*p["bulk_time"]), deadline - time.time()))
        streams = rng.choice(p["streams"])
        cap = rng.choice(p["cap"])
        params = f"TCP x{streams} cap {cap or 'none'} for {duration}s"
        log(f"STARTING bulk   TCP x{streams}, cap {cap or 'none'}, for {duration}s")
        cmd = ["iperf3", "-c", SRV_BULK, "-p", PORT, "-t", str(duration), "-P", str(streams), "-J"]
        if cap:
            cmd += ["-b", cap]
        try:
            r = node("c-bulk", *cmd, timeout=duration + 20)
            end = json.loads(r.stdout)["end"]
            record("bulk", params, round(end["sum_received"]["bits_per_second"] / 1e6, 2),
                   f"retr {end['sum_sent'].get('retransmits', 0)}")
        except Exception as e:
            record("bulk", params, detail=f"FAILED ({type(e).__name__})")


def atk_worker(rng, deadline):
    """Thread (--atk): every 6-25 s the attacker pings a server; ping fails = blocked by the firewall."""
    while True:
        stop.wait(min(rng.uniform(6, 25), max(0, deadline - time.time())))
        if stop.is_set() or deadline - time.time() < 3:
            return
        n = rng.randint(2, 5)
        target = rng.choice([SRV_VOIP, SRV_VIDEO, SRV_BULK])
        log(f"STARTING atk    {n} probe pings to {target} (should be blocked)")
        r = node("atk", "ping", "-c", str(n), "-W", "1", target)
        record("atk", f"{n} pings to {target}",
               detail="BLOCKED" if r.returncode != 0 else "PASSED (firewall off?)")


def voip_worker(deadline, out):
    """Thread: RTP calls of 20 s one after the other (a packet every 20 ms), saved in ping.txt."""
    log("STARTING voip   RTP call, 200 byte packets every 20 ms, continuous")
    open(f"{out}/ping.txt", "w").close()
    while not stop.is_set() and deadline - time.time() > 2:
        # a new call every 20 s, so there's a report now and then
        duration = int(min(20, deadline - time.time()))
        try:
            r = node("c-voip", "python3", RTP, "client", SRV_VOIP, "-i", "0.02", "-w", str(duration),
                     "-D", timeout=duration + 15)
        except Exception as e:
            record("voip", "", detail=f"FAILED ({type(e).__name__})")
            stop.wait(2)
            continue
        with open(f"{out}/ping.txt", "a") as f:
            f.write(r.stdout)
        rtt = re.search(r"rtt min/avg/max/mdev = [\d.]+/([\d.]+)/([\d.]+)/", r.stdout)
        loss = re.search(r"([\d.]+)% packet loss", r.stdout)
        if rtt:
            rtts = [float(t) for t in re.findall(r"time=([\d.]+) ms", r.stdout)]
            record("voip", "", verb="REPORT",
                   detail=f"RTT avg {rtt[1]} max {rtt[2]} ms, jitter {latency.jitter(rtts):.2f} ms, "
                          f"loss {loss[1] if loss else '?'}%")


def main():
    global session, start_time
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=0, help="seconds, 0 = until Ctrl+C")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--atk", action="store_true", help="also send traffic from the attacker")
    ap.add_argument("--out")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")

    session = qosi.find_session()
    # the same seed always gives the same traffic (used to compare rules and ml mode)
    seed = a.seed if a.seed is not None else random.randrange(1, 10**6)
    out = a.out or f"{ROOT}/results/traffic_{time.strftime('%Y%m%d_%H%M%S')}_seed{seed}"
    os.makedirs(out, exist_ok=True)
    deadline = time.time() + a.duration if a.duration else float("inf")

    # start the servers: rtp.py on srv-voip, iperf3 on srv-video and srv-bulk
    for n in ("srv-video", "srv-bulk"):
        node(n, "pkill", "iperf3")
    servers = [subprocess.Popen(["vcmd", "-c", f"{session}/srv-voip", "--", "python3", RTP, "server"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)]
    for n, log_file in (("srv-video", latency.VIDEO_LOG), ("srv-bulk", os.devnull)):
        servers.append(subprocess.Popen(["vcmd", "-c", f"{session}/{n}", "--",
                                         "iperf3", "-s", "-p", PORT, "--forceflush"],
                                        stdout=open(log_file, "w"), stderr=subprocess.DEVNULL,
                                        start_new_session=True))
    time.sleep(1)
    latency.start()  # live values for Grafana

    start_time = time.time()
    print(f"Random traffic: {f'{a.duration}s' if a.duration else 'until Ctrl+C'}, seed {seed}")
    log("run started")

    # each worker has its own generator, so the same seed always gives the same traffic
    workers = [
        threading.Thread(target=phase_worker, args=(random.Random(seed * 10), deadline)),
        threading.Thread(target=video_worker, args=(random.Random(seed * 10 + 1), deadline)),
        threading.Thread(target=bulk_worker, args=(random.Random(seed * 10 + 2), deadline)),
        threading.Thread(target=voip_worker, args=(deadline, out)),
    ]
    if a.atk:
        workers.append(threading.Thread(target=atk_worker, args=(random.Random(seed * 10 + 3), deadline)))
    for w in workers:
        w.daemon = True
        w.start()

    try:
        while time.time() < deadline:
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("stopping: waiting for running streams to finish (Ctrl+C again to force)")
    stop.set()  # tell every thread to stop after its current stream

    try:
        for w in workers:
            w.join()
    except KeyboardInterrupt:
        log("forced stop")
        for n, program in (("c-video", "iperf3"), ("c-bulk", "iperf3"), ("c-voip", "rtp.py client"),
                           ("atk", "ping")):
            node(n, "pkill", "-f", program)
    finally:
        for n in ("srv-video", "srv-bulk"):
            node(n, "pkill", "iperf3")
        node("srv-voip", "pkill", "-f", "rtp.py server")
        for s in servers:
            s.terminate()

    with open(f"{out}/events.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["t", "class", "params", "mbps", "detail"])
        w.writeheader()
        w.writerows(events)
    log("run finished")
    print(f"\nSaved {out}/events.csv and {out}/ping.txt")


if __name__ == "__main__":
    main()
