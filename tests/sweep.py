#!/usr/bin/env python3
"""Repeats the run_tests.py traffic while changing the conditions (load, delay, loss...).

Every option takes several values and all combinations are tested. Examples:
  sudo python3 tests/sweep.py --name load --video 4M 8M 12M 16M
  sudo python3 tests/sweep.py --name loss --loss 0% 1% 3%
  sudo python3 tests/sweep.py --name delay --delay 0ms 20ms 40ms
  sudo python3 tests/sweep.py --name tuning --scenarios on --bulk-ceil 10mbit 14mbit 19mbit

Delay is added in both directions, so 40ms means about 80ms more RTT.

Delay and loss are added with netem (tc) on every client and server, i.e. outside the chain.
The load and the scenarios are the ones of run_tests.py, which this file reuses (rt.*).
Results: results/<name>/sweep.csv and a graph when only one option has several values.
"""
import argparse
import csv
import itertools
import os
import re
import subprocess
import sys
import time

import run_tests as rt
import qosi

# the nodes where netem adds delay and loss
EDGE = ["c-voip", "c-video", "c-bulk", "atk", "srv-voip", "srv-video", "srv-bulk"]
COND = ["delay", "loss", "video", "bulk_ceil"]


def netem(delay, loss):
    """Sets the delay and loss on every client and server (0ms and 0% = remove them)."""
    for n in EDGE:
        rt.run(n, "tc", "qdisc", "del", "dev", "eth0", "root")

    spec = []
    if delay != "0ms":
        spec += ["delay", delay]
    if loss != "0%":
        spec += ["loss", loss]
    if not spec:
        return
    for n in EDGE:
        # e.g. tc qdisc add dev eth0 root netem delay 20ms loss 1%
        r = rt.run(n, "tc", "qdisc", "add", "dev", "eth0", "root", "netem", *spec)
        if r.returncode:
            sys.exit(f"netem failed on {n}: {r.stderr.strip()}")


def set_vnfs(active, c):
    """Turns the VNFs on or off; the policer can get another BULK_CEIL."""
    for v in rt.VNFS:
        if v not in active:
            rt.vnf(v, "off")
        elif v == "pol" and c["bulk_ceil"] != "default":
            subprocess.run(["docker", "exec", "-e", f"BULK_CEIL={c['bulk_ceil']}", "vnf-pol",
                            "python3", "/app/vnf.py", "on"], capture_output=True)
        else:
            rt.vnf(v, "on")


def one_run(scn, out, c):
    """One run of one scenario under condition c; returns its metrics."""
    path, active = rt.SCENARIOS[scn]
    os.makedirs(out, exist_ok=True)
    qosi.set_mode(path)
    set_vnfs(active, c)
    time.sleep(2)
    rt.run_load(out, c["video"])
    return rt.summarize(out)[0]


def number(value):
    """8M -> 8"""
    return float(re.sub(r"[^0-9.]", "", str(value)) or 0)


def plot(rows, x, scenarios, path):
    """Graph: RTT avg, RTT p95, bulk and video loss against the option that changed."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib missing: graph skipped")
        return
    panels = [("rtt_avg", "VoIP RTT avg (ms)"), ("rtt_p95", "VoIP RTT p95 (ms)"),
              ("bulk_mbps", "Bulk (Mbit/s)"), ("video_loss", "Video loss (%)")]
    fig, axs = plt.subplots(1, len(panels), figsize=(15, 3.6))
    for ax, (key, title) in zip(axs, panels):
        for scn in scenarios:
            points = [r for r in rows if r["scenario"] == scn]
            points.sort(key=lambda r: number(r[x]))
            ax.errorbar([number(r[x]) for r in points], [r[key] for r in points],
                        yerr=[r[f"{key}_std"] for r in points], marker="o", capsize=3, label=scn)
        ax.set(xlabel=x, title=title)
    axs[0].legend()
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    print(f"Saved {os.path.basename(path)}")


def save(rows, scenarios, base):
    """Saves sweep.csv and the graph."""
    with open(f"{base}/sweep.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"\nSaved {base}/sweep.csv")

    varied = [k for k in COND if len({r[k] for r in rows}) > 1]
    if len(varied) == 1:
        plot(rows, varied[0], scenarios, f"{base}/sweep_{varied[0]}.png")
    else:
        print("No graph: it needs exactly one option with several values. Use sweep.csv instead.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=time.strftime("sweep_%Y%m%d_%H%M%S"))
    ap.add_argument("--scenarios", nargs="+", default=["bypass", "off", "on"], choices=list(rt.SCENARIOS))
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--delay", nargs="+", default=["0ms"])
    ap.add_argument("--loss", nargs="+", default=["0%"])
    ap.add_argument("--video", nargs="+", default=[rt.VIDEO_BW], help="video rate")
    ap.add_argument("--bulk-ceil", nargs="+", default=["default"], help="limit for bulk, 5mbit or more")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")

    # every combination of the values, e.g. --loss 0% 1% 3% gives 3 conditions
    combos = list(itertools.product(a.delay, a.loss, a.video, a.bulk_ceil))
    minutes = len(combos) * len(a.scenarios) * a.runs * 50 / 60
    print(f"{len(combos)} condition(s) x {len(a.scenarios)} scenario(s) x {a.runs} run(s), about {minutes:.0f} min")

    qosi.SESSION = qosi.find_session()
    base = f"{rt.ROOT}/results/{a.name}"
    os.makedirs(base, exist_ok=True)
    servers = rt.start_servers()
    rows = []
    try:
        for i, values in enumerate(combos, 1):
            c = dict(zip(COND, values))
            label = "_".join(f"{k}{v}" for k, v in c.items()).replace("%", "p")
            print(f"\n######## [{i}/{len(combos)}] {c}")
            netem(c["delay"], c["loss"])
            for scn in a.scenarios:
                runs = []
                for k in range(1, a.runs + 1):
                    print(f"--- {scn} run {k}/{a.runs}")
                    runs.append(one_run(scn, f"{base}/{label}/{scn}/run{k}", c))
                row = {**c, "scenario": scn}
                for m in rt.KEYS:
                    row[m], row[f"{m}_std"] = rt.mean_std([r[m] for r in runs])
                rows.append(row)
    finally:
        netem("0ms", "0%")  # leave the network clean
        rt.clean_up(servers)

    if rows:
        save(rows, a.scenarios, base)
    rt.fix_owner()


if __name__ == "__main__":
    main()
