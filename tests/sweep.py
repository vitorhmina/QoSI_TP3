#!/usr/bin/env python3
"""Repeats the run_tests.py traffic while changing the conditions (load, delay, loss...).

Every option takes several values and all combinations are tested. Examples:
  sudo python3 tests/sweep.py --name load --video 4M 8M 12M 16M
  sudo python3 tests/sweep.py --name loss --loss 0% 1% 3% 5%
  sudo python3 tests/sweep.py --name wan --delay 0ms 40ms --jitter 0ms 15ms --scenarios off on
  sudo python3 tests/sweep.py --name policer --scenarios nopol on --video 8M 16M
  sudo python3 tests/sweep.py --name tuning --scenarios on --bulk-ceil 10mbit 14mbit 19mbit
  sudo python3 tests/sweep.py --name cls --scenarios on --cls-mode rules ml

Delay is added in both directions, so 40ms means about 80ms more RTT.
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

EDGE = ["c-voip", "c-video", "c-bulk", "atk", "srv-voip", "srv-video", "srv-bulk"]
COND = ["delay", "netem_jitter", "loss", "video", "bulk_streams", "bulk_ceil", "cls_mode", "voip_interval"]


def netem(delay, jitter, loss):
    for n in EDGE:
        rt.run(n, "tc", "qdisc", "del", "dev", "eth0", "root")

    spec = []
    if delay != "0ms" or jitter != "0ms":
        spec += ["delay", delay]
        if jitter != "0ms":
            spec.append(jitter)
    if loss != "0%":
        spec += ["loss", loss]
    if not spec:
        return
    for n in EDGE:
        r = rt.run(n, "tc", "qdisc", "add", "dev", "eth0", "root", "netem", *spec)
        if r.returncode:
            sys.exit(f"netem failed on {n}: {r.stderr.strip()}")


def set_vnfs(active, c):
    for v in rt.VNFS:
        if v not in active:
            rt.vnf(v, "off")
        elif v == "cls":
            subprocess.run(["docker", "exec", "vnf-cls", "python3", "/app/vnf.py", "on", c["cls_mode"]],
                           capture_output=True)
        elif v == "pol" and c["bulk_ceil"] != "default":
            subprocess.run(["docker", "exec", "-e", f"BULK_CEIL={c['bulk_ceil']}", "vnf-pol",
                            "python3", "/app/vnf.py", "on"], capture_output=True)
        else:
            rt.vnf(v, "on")


def one_run(scn, out, c):
    path, active = rt.SCENARIOS[scn]
    os.makedirs(out, exist_ok=True)
    qosi.set_mode(path)
    set_vnfs(active, c)
    time.sleep(2)
    rt.run_load(out, c["video"], c["bulk_streams"], c["voip_interval"])
    return rt.summarize(out)[0]


def number(value):
    """8M -> 8"""
    return float(re.sub(r"[^0-9.]", "", str(value)) or 0)


def plot(rows, x, scenarios, path):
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
    with open(f"{base}/sweep.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"\nSaved {base}/sweep.csv")

    varied = [k for k in COND if len({r[k] for r in rows}) > 1]
    if len(varied) == 1 and varied[0] not in ("cls_mode", "voip_interval"):
        plot(rows, varied[0], scenarios, f"{base}/sweep_{varied[0]}.png")
    else:
        print("No graph: it needs exactly one option with several (numeric) values. Use sweep.csv instead.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=time.strftime("sweep_%Y%m%d_%H%M%S"))
    ap.add_argument("--scenarios", nargs="+", default=["bypass", "off", "on"], choices=list(rt.SCENARIOS))
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--delay", nargs="+", default=["0ms"])
    ap.add_argument("--jitter", nargs="+", default=["0ms"])
    ap.add_argument("--loss", nargs="+", default=["0%"])
    ap.add_argument("--video", nargs="+", default=[rt.VIDEO_BW], help="video rate")
    ap.add_argument("--bulk-streams", nargs="+", type=int, default=[4])
    ap.add_argument("--bulk-ceil", nargs="+", default=["default"], help="limit for bulk, 9mbit or more")
    ap.add_argument("--cls-mode", nargs="+", default=["rules"], choices=["rules", "ml", "collect"])
    ap.add_argument("--voip-interval", nargs="+", default=[rt.VOIP_INTERVAL], help="seconds between packets")
    ap.add_argument("--duration", type=int, default=0, help="seconds of video (default 30)")
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")
    if a.duration:
        rt.DUR_VIDEO = a.duration
        rt.DUR_PING = a.duration + 5
        rt.DUR_BULK = max(5, a.duration - 10)

    combos = list(itertools.product(a.delay, a.jitter, a.loss, a.video, a.bulk_streams,
                                    a.bulk_ceil, a.cls_mode, a.voip_interval))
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
            netem(c["delay"], c["netem_jitter"], c["loss"])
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
        netem("0ms", "0ms", "0%")
        rt.clean_up(servers)

    if rows:
        save(rows, a.scenarios, base)
    rt.fix_owner()


if __name__ == "__main__":
    main()
