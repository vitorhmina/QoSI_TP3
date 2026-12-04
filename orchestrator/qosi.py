#!/usr/bin/env python3
"""Switches the traffic between the VNF chain and the direct link (bypass).

Usage: sudo python3 orchestrator/qosi.py chain|bypass
"""
import glob
import os
import subprocess
import sys

CLIENTS, SERVERS = "10.0.1.0/24", "10.0.20.0/24"
SESSION = None


def find_session():
    """Folder of the most recent CORE session."""
    for d in sorted(glob.glob("/tmp/pycore.*"), key=os.path.getmtime, reverse=True):
        if os.path.exists(f"{d}/r1.pid") and os.path.exists(f"{d}/r2.pid"):
            return d
    sys.exit("No active CORE session: open topology/chain.xml and press play.")


def run_in(node, *cmd):
    r = subprocess.run(["vcmd", "-c", f"{SESSION}/{node}", "--", *cmd], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"Failed on {node}: {' '.join(cmd)}\n{(r.stderr or r.stdout).strip()}")
    return r.stdout


def route(node, dest, via):
    run_in(node, "ip", "route", "replace", dest, "via", via)


def set_mode(mode):
    # Docker sets this to DROP when it restarts, and then CORE has no connectivity
    subprocess.run(["iptables", "-P", "FORWARD", "ACCEPT"], check=True)

    if mode == "chain":
        route("r1", SERVERS, "10.0.100.2")
        route("r2", CLIENTS, "10.0.100.17")
    else:
        route("r1", SERVERS, "10.0.200.2")
        route("r2", CLIENTS, "10.0.200.1")
    print("r1:", run_in("r1", "ip", "route", "get", "10.0.20.10").splitlines()[0])
    print("r2:", run_in("r2", "ip", "route", "get", "10.0.1.10").splitlines()[0])


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("chain", "bypass"):
        sys.exit("Usage: sudo python3 orchestrator/qosi.py chain|bypass")
    SESSION = find_session()
    set_mode(sys.argv[1])
    print(f"Path {sys.argv[1]} active ({SESSION})")
