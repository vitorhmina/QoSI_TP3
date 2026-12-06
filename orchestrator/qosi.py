#!/usr/bin/env python3
"""Switches the traffic between the VNF chain and the direct link (bypass).

Two paths between r1 and r2 exist in the topology (topology/chain.xml):
  chain   r1 -> fw -> cls -> pol -> mon -> r2   (10.0.100.x, the VNFs)
  bypass  r1 -> r2 directly                       (10.0.200.x, to compare without the VNFs)
Choosing the path is just changing two static routes: on r1 towards the servers and on r2
towards the clients. Static routes because a routing protocol like OSPF would pick the
shorter bypass by itself.

The test scripts import this file and call find_session() and set_mode().

Usage: sudo python3 orchestrator/qosi.py chain|bypass
"""
import glob
import os
import subprocess
import sys

CLIENTS, SERVERS = "10.0.1.0/24", "10.0.20.0/24"
SESSION = None  # folder of the CORE session, e.g. /tmp/pycore.12345


def find_session():
    """Folder of the most recent CORE session."""
    # CORE keeps each running session in /tmp/pycore.<number>, with a file per node;
    # pick the newest one that has r1 and r2 running
    for d in sorted(glob.glob("/tmp/pycore.*"), key=os.path.getmtime, reverse=True):
        if os.path.exists(f"{d}/r1.pid") and os.path.exists(f"{d}/r2.pid"):
            return d
    sys.exit("No active CORE session: open topology/chain.xml and press play.")


def run_in(node, *cmd):
    """Runs a command inside a CORE node (vcmd) and stops with an error if it fails."""
    r = subprocess.run(["vcmd", "-c", f"{SESSION}/{node}", "--", *cmd], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"Failed on {node}: {' '.join(cmd)}\n{(r.stderr or r.stdout).strip()}")
    return r.stdout


def route(node, dest, via):
    """e.g. route("r1", "10.0.20.0/24", "10.0.100.2") runs on r1: ip route replace 10.0.20.0/24 via 10.0.100.2"""
    run_in(node, "ip", "route", "replace", dest, "via", via)


def set_mode(mode):
    """Sends the traffic through the chain or through the bypass."""
    # Docker sets this to DROP when it restarts, and then CORE has no connectivity
    subprocess.run(["iptables", "-P", "FORWARD", "ACCEPT"], check=True)

    if mode == "chain":
        route("r1", SERVERS, "10.0.100.2")    # r1 sends to the firewall (its eth0)
        route("r2", CLIENTS, "10.0.100.17")   # r2 sends back to the monitor (its eth1)
    else:
        route("r1", SERVERS, "10.0.200.2")    # r1 sends straight to r2
        route("r2", CLIENTS, "10.0.200.1")    # r2 sends straight to r1
    # show which way the packets go now
    print("r1:", run_in("r1", "ip", "route", "get", "10.0.20.10").splitlines()[0])
    print("r2:", run_in("r2", "ip", "route", "get", "10.0.1.10").splitlines()[0])


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("chain", "bypass"):
        sys.exit("Usage: sudo python3 orchestrator/qosi.py chain|bypass")
    SESSION = find_session()
    set_mode(sys.argv[1])
    print(f"Path {sys.argv[1]} active ({SESSION})")
