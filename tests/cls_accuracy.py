#!/usr/bin/env python3
"""Compares the rules with the ML model, using the same random traffic for both.

For each mode: turn the classifier on in that mode, run tests/traffic.py with the same seed,
copy the flows the classifier saved (true class from the server, predicted class) and score them:
accuracy, precision, recall and F1 per class, and the confusion matrix.

Usage: sudo python3 tests/cls_accuracy.py [--duration 180] [--seed N] [--modes rules ml]
"""
import argparse
import csv
import glob
import os
import random
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLASSES = ["voip", "video", "bulk"]
FLOWS = "/var/log/cls.flows.csv"

# the rules mode doesn't save the flows, collect makes the same decisions and does
VNF_MODE = {"rules": "collect", "ml": "ml"}


def sh(*cmd, check=True):
    """Runs a command; with check=True it stops with the error if it fails."""
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"failed: {' '.join(cmd)}\n{(r.stderr or r.stdout).strip()}")
    return r


def check_setup():
    """Stops early if CORE, the classifier or the chain route are not ready."""
    if os.geteuid() != 0:
        sys.exit("Run with sudo.")
    sessions = sorted(glob.glob("/tmp/pycore.*"), key=os.path.getmtime, reverse=True)
    if not sessions:
        sys.exit("No CORE session: open topology/chain.xml and press play.")
    if sh("docker", "exec", "vnf-cls", "true", check=False).returncode:
        sys.exit("vnf-cls is not running: press play in CORE.")
    route = sh("vcmd", "-c", f"{sessions[0]}/r1", "--", "ip", "route", "get", "10.0.20.10", check=False)
    if "10.0.100.2" not in route.stdout:
        sys.exit("Traffic is not going through the VNF chain: sudo python3 orchestrator/qosi.py chain")


def run_mode(mode, duration, seed, out):
    """Runs the random traffic in one mode and returns the labelled flows."""
    os.makedirs(out, exist_ok=True)
    sh("docker", "exec", "vnf-cls", "python3", "/app/vnf.py", "on", VNF_MODE[mode])
    # start from an empty flows file and an empty conntrack, so old flows don't count
    sh("docker", "exec", "vnf-cls", "rm", "-f", FLOWS)
    sh("docker", "exec", "vnf-cls", "conntrack", "-F", check=False)
    time.sleep(1)

    print(f"\n=== {mode}: {duration}s of random traffic (seed {seed}) ===", flush=True)
    subprocess.run([sys.executable, f"{ROOT}/tests/traffic.py", "--duration", str(duration),
                    "--seed", str(seed), "--out", f"{out}/traffic"])
    time.sleep(2)

    if sh("docker", "cp", f"vnf-cls:{FLOWS}", f"{out}/flows.csv", check=False).returncode:
        print(f"no flows recorded in {mode} mode")
        return []
    with open(f"{out}/flows.csv", newline="") as f:
        return [r for r in csv.DictReader(f) if r["label"] in CLASSES]


def metrics(rows):
    """Returns the scores and the confusion matrix (conf[real class][predicted class])."""
    conf = {c: {p: 0 for p in CLASSES} for c in CLASSES}
    for r in rows:
        conf[r["label"]][r["pred"]] += 1

    correct = sum(conf[c][c] for c in CLASSES)
    m = {"flows": len(rows), "accuracy": correct / max(1, len(rows))}
    for c in CLASSES:
        total = sum(conf[c].values())
        predicted = sum(conf[real][c] for real in CLASSES)
        # precision: of the flows called c, how many were c; recall: of the real c flows, how many were found
        precision = conf[c][c] / predicted if predicted else 0.0
        recall = conf[c][c] / total if total else 0.0
        f1 = 0.0
        if precision + recall > 0:
            f1 = 2 * precision * recall / (precision + recall)
        m[f"{c}_n"] = total
        m[f"{c}_precision"] = precision
        m[f"{c}_recall"] = recall
        m[f"{c}_f1"] = f1
    m["macro_f1"] = sum(m[f"{c}_f1"] for c in CLASSES) / len(CLASSES)
    return m, conf


def show(mode, m, conf, rows, out):
    """Prints the scores and the confusion matrix, and saves the wrong decisions in errors.csv."""
    print(f"\n--- {mode}: {m['flows']} flows, accuracy {m['accuracy'] * 100:.1f}%, "
          f"macro F1 {m['macro_f1']:.3f}")
    print("confusion (rows = true, cols = predicted)")
    print("         " + "".join(f"{c:>8}" for c in CLASSES) + "   precision  recall")
    for c in CLASSES:
        counts = "".join(f"{conf[c][p]:8}" for p in CLASSES)
        print(f"{c:8} {counts}   {m[f'{c}_precision'] * 100:8.1f}%  {m[f'{c}_recall'] * 100:5.1f}%")

    errors = [r for r in rows if r["label"] != r["pred"]]
    with open(f"{out}/errors.csv", "w", newline="") as f:
        if errors:
            w = csv.DictWriter(f, fieldnames=list(errors[0]))
            w.writeheader()
            w.writerows(errors)
    for r in errors[:10]:
        print(f"  wrong: {r['flow']:40} true {r['label']:5} -> {r['pred']}")
    if len(errors) > 10:
        print(f"  ... {len(errors) - 10} more in {out}/errors.csv")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=180, help="seconds of traffic per mode")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--modes", nargs="+", default=["rules", "ml"], choices=list(VNF_MODE))
    ap.add_argument("--name")
    a = ap.parse_args()
    check_setup()

    seed = a.seed if a.seed is not None else random.randrange(1, 10**6)
    name = a.name or f"cls_acc_{time.strftime('%Y%m%d_%H%M%S')}_seed{seed}"
    base = f"{ROOT}/results/{name}"

    summary = []
    for mode in a.modes:
        out = f"{base}/{mode}"
        rows = run_mode(mode, a.duration, seed, out)
        m, conf = metrics(rows)
        show(mode, m, conf, rows, out)
        row = {"mode": mode, "seed": seed, "duration": a.duration}
        for k, v in m.items():
            row[k] = round(v, 4)
        summary.append(row)
    sh("docker", "exec", "vnf-cls", "python3", "/app/vnf.py", "on", "rules")  # back to the normal mode

    with open(f"{base}/summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(summary[0]))
        w.writeheader()
        w.writerows(summary)

    print(f"\n{'mode':6} {'flows':>6} {'accuracy':>9} {'macro F1':>9}  "
          + "  ".join(f"{c + ' F1':>8}" for c in CLASSES))
    for s in summary:
        print(f"{s['mode']:6} {s['flows']:6} {s['accuracy'] * 100:8.1f}% {s['macro_f1']:9.3f}  "
              + "  ".join(f"{s[c + '_f1']:8.3f}" for c in CLASSES))
    print(f"\nSaved {base}/summary.csv (vnf-cls is back in rules mode)")


if __name__ == "__main__":
    main()
