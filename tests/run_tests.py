#!/usr/bin/env python3
"""Sends the same traffic through 4 scenarios and compares the results.

  bypass  direct link, no VNFs
  off     through the chain, with the VNFs off
  nopol   firewall and classifier on, policer off
  on      everything on

The same load in every run (run_load):
  t = 0 s   VoIP: RTP call, 200 bytes every 20 ms, for 35 s
  t = 0 s   video: iperf3 UDP 8 Mbit/s for 30 s
  t = 5 s   bulk: 4 iperf3 TCP streams for 20 s, which fill the 20 Mbit/s link
Before the load, 3 pings from the attacker check if the firewall blocks it.
Each scenario is repeated --runs times and the results are mean +- standard deviation.
Results: results/<name>/ (summary.csv, graphs, and the raw files of every run).

Usage: sudo python3 tests/run_tests.py [--name NAME] [--runs N] [--scenarios bypass off nopol on]
"""
import argparse
import csv
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))
import latency
import qosi

PORT = "5301"
DUR_PING = 35
DUR_VIDEO = 30
DUR_BULK = 20
BULK_DELAY = 5
VIDEO_BW = "8M"

# real VoIP: an RTP stream like a G.711 call, 200 byte packets every 20 ms (tests/rtp.py)
RTP = os.path.join(ROOT, "tests", "rtp.py")
VOIP_INTERVAL = "0.02"

VNFS = ("fw", "cls", "pol")
CONTAINERS = ("fw", "cls", "pol", "mon")

# scenario: (path, VNFs that are on); the monitor is always on, it is the measuring point
SCENARIOS = {
    "bypass": ("bypass", ()),
    "off": ("chain", ()),
    "nopol": ("chain", ("fw", "cls")),
    "on": ("chain", VNFS),
}

# the metrics of every run (rtt = VoIP round trip time, p95 = 95 % of the packets took less)
KEYS = ["rtt_avg", "rtt_p95", "rtt_max", "jitter", "voip_loss",
        "video_mbps", "video_jitter", "video_loss", "bulk_mbps", "bulk_retr",
        "vnf_cpu", "vnf_mem_mb", "fw_cpu", "cls_cpu", "pol_cpu", "mon_cpu"]
NAN = float("nan")


def vcmd(node):
    """Start of a command that runs inside a CORE node."""
    return ["vcmd", "-c", f"{qosi.SESSION}/{node}", "--"]


def run(node, *cmd):
    """Runs a command in a node and waits for it."""
    return subprocess.run(vcmd(node) + list(cmd), capture_output=True, text=True)


def start(node, outfile, *cmd):
    """Starts a command in a node in the background, its output goes to outfile."""
    return subprocess.Popen(vcmd(node) + list(cmd), stdout=open(outfile, "w"), stderr=subprocess.DEVNULL)


def vnf(name, action):
    """Turns a VNF on or off, e.g. vnf("pol", "off") runs: docker exec vnf-pol python3 /app/vnf.py off"""
    subprocess.run(["docker", "exec", f"vnf-{name}", "python3", "/app/vnf.py", action], capture_output=True)


def start_servers():
    """Starts the 3 servers and latency.py (live values for Grafana)."""
    for n in ("srv-video", "srv-bulk"):
        run(n, "pkill", "iperf3")
    servers = [
        start("srv-voip", os.devnull, "python3", RTP, "server"),
        start("srv-video", latency.VIDEO_LOG, "iperf3", "-s", "-p", PORT, "--forceflush"),
        start("srv-bulk", os.devnull, "iperf3", "-s", "-p", PORT),
    ]
    time.sleep(1)
    latency.start()
    return servers


def clean_up(servers):
    """Stop the servers and leave the chain with everything on."""
    for n in ("srv-video", "srv-bulk"):
        run(n, "pkill", "iperf3")
    run("srv-voip", "pkill", "-f", "rtp.py server")
    for s in servers:
        s.terminate()
    qosi.set_mode("chain")
    for v in VNFS:
        vnf(v, "on")


def fix_owner():
    # the tests run with sudo, so the results would belong to root
    if os.environ.get("SUDO_USER"):
        subprocess.run(["chown", "-R", os.environ["SUDO_USER"], f"{ROOT}/results"])


def to_mb(text):
    """12.5MiB -> 12.5"""
    m = re.match(r"([\d.]+)\s*([A-Za-z]+)", text.strip())
    if not m:
        return NAN
    units = {"B": 1 / 2**20, "KIB": 1 / 1024, "MIB": 1, "GIB": 1024,
             "KB": 1e3 / 2**20, "MB": 1e6 / 2**20, "GB": 1e9 / 2**20}
    return float(m[1]) * units.get(m[2].upper(), NAN)


def sample_resources(path, stop):
    """Saves the CPU and memory of the VNFs until stop is set."""
    names = [f"vnf-{v}" for v in CONTAINERS]
    with open(path, "w") as f:
        f.write("time,vnf,cpu_pct,mem_mb\n")
        while not stop.is_set():
            r = subprocess.run(["docker", "stats", "--no-stream", "--format",
                                "{{.Name}},{{.CPUPerc}},{{.MemUsage}}", *names],
                               capture_output=True, text=True)
            now = time.time()
            for line in r.stdout.splitlines():
                try:
                    name, cpu, mem = line.split(",", 2)
                    cpu = float(cpu.rstrip("%"))
                except ValueError:
                    continue
                f.write(f"{now:.1f},{name.replace('vnf-', '')},{cpu:.2f},{to_mb(mem.split('/')[0]):.1f}\n")
            f.flush()
            stop.wait(0.5)


def run_load(out, video_rate=VIDEO_BW):
    """VoIP and video first, then bulk a few seconds later to fill the link."""
    # VNF CPU and memory are sampled during the whole load, in another thread
    vnf("mon", "on")  # also clears mon.csv
    time.sleep(3)
    stop = threading.Event()
    sampler = threading.Thread(target=sample_resources, args=(f"{out}/resources.csv", stop), daemon=True)
    sampler.start()
    try:
        voip = start("c-voip", f"{out}/ping.txt", "python3", RTP, "client", "10.0.20.10",
                     "-i", VOIP_INTERVAL, "-w", str(DUR_PING), "-D")
        video = start("c-video", f"{out}/video.json", "iperf3", "-c", "10.0.20.20", "-p", PORT,
                      "-u", "-b", video_rate, "-t", str(DUR_VIDEO), "-J")
        time.sleep(BULK_DELAY)
        bulk = start("c-bulk", f"{out}/bulk.json", "iperf3", "-c", "10.0.20.30", "-p", PORT,
                     "-t", str(DUR_BULK), "-P", "4", "-J")
        for p in (voip, video, bulk):
            p.wait()
    finally:
        stop.set()
        sampler.join(timeout=10)
    time.sleep(2)
    # copy the monitor's per-second counts out of the container
    subprocess.run(["docker", "cp", "vnf-mon:/var/log/mon.csv", f"{out}/mon.csv"], capture_output=True)


def run_once(scn, out):
    """One run of one scenario: path, VNFs on/off, attacker check, then the load."""
    path, active = SCENARIOS[scn]
    os.makedirs(out, exist_ok=True)
    qosi.set_mode(path)
    for v in VNFS:
        vnf(v, "on" if v in active else "off")
    time.sleep(2)

    # ping returns an error code when no reply came back = blocked
    r = run("atk", "ping", "-c", "3", "-W", "1", "10.0.20.10")
    result = "blocked" if r.returncode else "passed"
    with open(f"{out}/atk.txt", "w") as f:
        f.write(f"{r.stdout}\nRESULT: {result}\n")
    print("  atk ->", result)

    run_load(out)


def average(values):
    return sum(values) / len(values) if values else NAN


def read_ping(path):
    """Times, RTTs and loss from the rtp.py output (ping.txt)."""
    with open(path) as f:
        text = f.read()
    times, rtts = [], []
    for m in re.finditer(r"\[(\d+\.\d+)\].*time=([\d.]+) ms", text):
        times.append(float(m[1]))
        rtts.append(float(m[2]))
    loss = re.search(r"([\d.]+)% packet loss", text)
    return times, rtts, float(loss[1]) if loss else NAN


def read_resources(path):
    """Mean CPU and memory per VNF during the load, from resources.csv."""
    cpu = {v: [] for v in CONTAINERS}
    mem = {v: [] for v in CONTAINERS}
    try:
        with open(path) as f:
            for r in csv.DictReader(f):
                if r["vnf"] in cpu:
                    cpu[r["vnf"]].append(float(r["cpu_pct"]))
                    mem[r["vnf"]].append(float(r["mem_mb"]))
    except (OSError, ValueError, KeyError):
        pass
    res = {f"{v}_cpu": average(cpu[v]) for v in CONTAINERS}
    res["vnf_cpu"] = sum(average(cpu[v]) for v in CONTAINERS)
    res["vnf_mem_mb"] = sum(average(mem[v]) for v in CONTAINERS)
    return res


def summarize(d):
    """Reads the files of one run. Returns the metrics, plus the ping times and RTTs for the graph."""
    times, rtts, loss = read_ping(f"{d}/ping.txt")
    ordered = sorted(rtts)
    diffs = [abs(a - b) for a, b in zip(rtts, rtts[1:])]
    s = {
        "rtt_avg": average(rtts),
        # p95: sort the RTTs and take the one at 95 % of the list
        "rtt_p95": ordered[int(0.95 * len(ordered))] if ordered else NAN,
        "rtt_max": max(rtts, default=NAN),
        "jitter": average(diffs),  # mean difference between consecutive RTTs
        "voip_loss": loss,
        "video_mbps": NAN, "video_jitter": NAN, "video_loss": NAN,
        "bulk_mbps": NAN, "bulk_retr": NAN,
    }
    try:
        with open(f"{d}/video.json") as f:
            v = json.load(f)["end"]["sum"]
        s["video_mbps"] = v["bits_per_second"] / 1e6
        s["video_jitter"] = v["jitter_ms"]
        s["video_loss"] = v["lost_percent"]
    except Exception:
        print(f"  WARNING: could not parse {d}/video.json")
    try:
        with open(f"{d}/bulk.json") as f:
            b = json.load(f)["end"]
        s["bulk_mbps"] = b["sum_received"]["bits_per_second"] / 1e6
        s["bulk_retr"] = b["sum_sent"]["retransmits"]
    except Exception:
        print(f"  WARNING: could not parse {d}/bulk.json")
    if os.path.exists(f"{d}/atk.txt"):
        with open(f"{d}/atk.txt") as f:
            s["atk_blocked"] = "RESULT: blocked" in f.read()
    s.update(read_resources(f"{d}/resources.csv"))
    return s, times, rtts


def mean_std(values):
    """Mean and standard deviation of the runs."""
    std = statistics.stdev(values) if len(values) > 1 else 0.0
    return sum(values) / len(values), std


def print_table(names, blocked, mean, std, n_runs):
    """Prints the results table on the screen."""
    print(f"\n(mean ± std over {n_runs} run(s); cpu = % of one core, averaged during the load)")
    print(" " * 16 + "".join(f"{n:>18}" for n in names))
    print(f"{'atk_blocked':16}" + "".join(f"{'yes' if blocked[n] else 'no':>18}" for n in names))
    for k in KEYS:
        cells = [f"{mean[n][k]:>11.2f} ± {std[n][k]:<4.2f}" for n in names]
        print(f"{k:16}" + "".join(cells))


def write_summary(path, names, blocked, mean, std):
    """Saves the results table in summary.csv."""
    header = ["metric"]
    atk = ["atk_blocked"]
    for n in names:
        header += [n, f"{n}_std"]
        atk += [blocked[n], ""]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerow(atk)
        for k in KEYS:
            row = [k]
            for n in names:
                row += [round(mean[n][k], 4), round(std[n][k], 4)]
            w.writerow(row)


def plot_latency(plt, res, path):
    """Graph: VoIP RTT over time, one line per scenario (voip_latency.png)."""
    fig, ax = plt.subplots(figsize=(9, 4))
    for scn, runs in res.items():
        _, times, rtts = runs[0]
        if times:
            ax.plot([t - times[0] for t in times], rtts, label=scn)
    ax.set(xlabel="time (s)", ylabel="VoIP RTT (ms, log)", yscale="log", title="VoIP latency under load")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=130)


def plot_comparison(plt, names, mean, std, n_runs, path):
    """Graph: bars per scenario for RTT, jitter, bulk, video loss and CPU (comparison.png)."""
    panels = [("rtt_avg", "VoIP RTT avg (ms)"), ("jitter", "VoIP jitter (ms)"),
              ("bulk_mbps", "Bulk (Mbit/s)"), ("video_loss", "Video loss (%)"),
              ("vnf_cpu", "VNF CPU (% of a core)")]
    fig, axs = plt.subplots(1, len(panels), figsize=(17, 3.5))
    for ax, (k, title) in zip(axs, panels):
        ax.bar(names, [mean[n][k] for n in names], yerr=[std[n][k] for n in names], capsize=4)
        ax.set_title(title)
    fig.suptitle(f"mean ± std over {n_runs} run(s)", fontsize=9)
    fig.tight_layout()
    fig.savefig(path, dpi=130)


def plot_cpu(plt, names, mean, path):
    """Graph: CPU of each VNF per scenario (resources.png)."""
    fig, ax = plt.subplots(figsize=(8, 4))
    bottom = [0.0] * len(names)
    for v in CONTAINERS:
        values = [mean[n][f"{v}_cpu"] for n in names]
        values = [0.0 if x != x else x for x in values]  # NaN
        ax.bar(names, values, bottom=bottom, label=f"vnf-{v}")
        bottom = [b + x for b, x in zip(bottom, values)]
    ax.set(ylabel="CPU (% of one core)", title="VNF CPU use during the load")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=130)


def plot_throughput(plt, mon_csv, path):
    """Graph: Mbit/s per class after the chain, from the monitor (mon_on.png)."""
    with open(mon_csv) as f:
        rows = list(csv.DictReader(f))
    x = [int(r["time"]) - int(rows[0]["time"]) for r in rows]
    classes = ["voip", "video", "bulk"]
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.stackplot(x, *[[float(r[f"{c}_mbps"]) for r in rows] for c in classes], labels=classes)
    ax.set(xlabel="time (s)", ylabel="Mbit/s", title="Throughput per class after the chain (VNFs on)")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=130)


def report(res, base):
    """Means, table, summary.csv and graphs."""
    names = list(res)
    n_runs = len(res[names[0]])
    mean, std, blocked = {}, {}, {}
    for scn, runs in res.items():
        mean[scn], std[scn] = {}, {}
        for k in KEYS:
            mean[scn][k], std[scn][k] = mean_std([r[0][k] for r in runs])
        blocked[scn] = all(r[0]["atk_blocked"] for r in runs)

    print_table(names, blocked, mean, std, n_runs)
    write_summary(f"{base}/summary.csv", names, blocked, mean, std)

    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib missing: skipping graphs")
        return
    plot_latency(plt, res, f"{base}/voip_latency.png")
    plot_comparison(plt, names, mean, std, n_runs, f"{base}/comparison.png")
    plot_cpu(plt, names, mean, f"{base}/resources.png")
    try:
        plot_throughput(plt, f"{base}/on/run1/mon.csv", f"{base}/mon_on.png")
    except Exception:
        pass
    print(f"\nSaved summary.csv and graphs in {base}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default=time.strftime("%Y%m%d_%H%M%S"))  # folder in results/
    ap.add_argument("--runs", type=int, default=1)  # repetitions of each scenario
    ap.add_argument("--scenarios", nargs="+", default=list(SCENARIOS), choices=list(SCENARIOS))
    a = ap.parse_args()
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")

    qosi.SESSION = qosi.find_session()
    base = f"{ROOT}/results/{a.name}"
    os.makedirs(base, exist_ok=True)
    servers = start_servers()
    res = {}
    try:
        # run 1 of every scenario, then run 2 of every scenario, ...
        for k in range(1, a.runs + 1):
            for scn in a.scenarios:
                print(f"\n=== run {k}/{a.runs}, scenario {scn} ===")
                d = f"{base}/{scn}/run{k}"
                run_once(scn, d)
                res.setdefault(scn, []).append(summarize(d))
    finally:
        clean_up(servers)  # always, even after Ctrl+C or an error
    if res:
        report(res, base)
    fix_owner()


if __name__ == "__main__":
    main()
