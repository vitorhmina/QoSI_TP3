#!/usr/bin/env python3
"""Classifier VNF: picks a class for each new flow and marks its packets with a DSCP.

Modes:
  rules    looks at the protocol of the first packet
  ml       looks at the first packets of the flow and asks the model in ml/
  collect  same as rules, but saves every flow so the model can be trained with it

Usage: vnf.py on [mode] | off | status | mode [mode] | train | logs
"""
import csv
import glob
import json
import os
import subprocess
import sys
import threading
import time

ML_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ml")
sys.path.insert(0, ML_DIR)
from features import FEATURES, Flow
from model import Model

LOGFILE = "/var/log/cls.log"
STATS = "/var/log/cls.stats.json"
MODEFILE = "/var/log/cls.mode"
FLOWS_CSV = "/var/log/cls.flows.csv"
MODEL = os.path.join(ML_DIR, "model.joblib")
MODEL_META = os.path.join(ML_DIR, "model.meta.json")

IN_IF = "eth0"
QUEUE = 1
METRICS_PORT = 9100
MODES = ("rules", "ml", "collect")

# class: (label, dscp, iptables mark)
CLASSES = {
    "voip": ("EF", 46, 1),
    "video": ("AF31", 26, 2),
    "bulk": ("BE", 0, 3),
}
PENDING = 4  # mark for flows we haven't decided yet

# which server each application uses, only needed to check if a decision was right
SERVERS = {"10.0.20.10": "voip", "10.0.20.20": "video", "10.0.20.30": "bulk"}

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


def ipt(*args):
    subprocess.run(["iptables", "-t", "mangle", *args], check=True)


def off():
    subprocess.run(["iptables", "-t", "mangle", "-F", "FORWARD"], capture_output=True)
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    emit("cls: off")


def on(mode=None):
    mode = mode or os.environ.get("CLS_MODE", "rules")
    if mode not in MODES:
        sys.exit(f"mode must be one of {MODES}")
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()
    with open(MODEFILE, "w") as f:
        f.write(mode)

    base = ["-A", "FORWARD", "-i", IN_IF]

    # flows we already know get their mark back from conntrack
    ipt(*base, "-m", "mark", "--mark", "0", "-j", "CONNMARK", "--restore-mark")

    for _, dscp, mark in CLASSES.values():
        match = ["-m", "mark", "--mark", str(mark)]
        ipt(*base, *match, "-j", "CONNMARK", "--save-mark")
        ipt(*base, *match, "-j", "DSCP", "--set-dscp", str(dscp))
        ipt(*base, *match, "-j", "ACCEPT")

    # undecided flows go as best effort. The mark isn't saved, so the next packet is checked again
    ipt(*base, "-m", "mark", "--mark", str(PENDING), "-j", "DSCP", "--set-dscp", "0")
    ipt(*base, "-m", "mark", "--mark", str(PENDING), "-j", "ACCEPT")

    # everything else goes to the daemon, or straight through if it isn't running
    ipt(*base, "-j", "NFQUEUE", "--queue-num", str(QUEUE), "--queue-bypass")

    subprocess.Popen([sys.executable, os.path.abspath(__file__), "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    emit(f"cls: classification active (Scapy + NFQUEUE, mode {mode})")


def read_mode():
    try:
        with open(MODEFILE) as f:
            return f.read().strip()
    except OSError:
        return "rules"


def classify_rules(ip):
    from scapy.layers.inet import ICMP, UDP
    if ip.haslayer(ICMP):
        return "voip"  # pings to the VoIP server (the firewall only lets c-voip's through)
    if ip.haslayer(UDP):
        # a real call: RTP (version 2) to a port in the usual RTP range
        data = bytes(ip[UDP].payload)
        is_rtp = len(data) >= 12 and data[0] >> 6 == 2
        if is_rtp and 16384 <= ip[UDP].dport <= 32767:
            return "voip"
        return "video"
    return "bulk"


def flow_key(ip):
    from scapy.layers.inet import ICMP, TCP, UDP
    if ip.haslayer(TCP):
        return ("tcp", ip.src, ip[TCP].sport, ip.dst, ip[TCP].dport)
    if ip.haslayer(UDP):
        return ("udp", ip.src, ip[UDP].sport, ip.dst, ip[UDP].dport)
    if ip.haslayer(ICMP):
        return ("icmp", ip.src, ip[ICMP].id or 0, ip.dst, 0)
    return (str(ip.proto), ip.src, 0, ip.dst, 0)


def real_class(key):
    proto, _, _, dst, _ = key
    cls = SERVERS.get(dst, "")
    # video is always UDP here, the TCP connection is just iperf3 control
    if cls == "video" and proto == "tcp":
        return "bulk"
    return cls


def save_flow(mode, key, label, pred, vec):
    is_new = not os.path.exists(FLOWS_CSV)
    with open(FLOWS_CSV, "a", newline="") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["time", "mode", "flow", "label", "pred", *FEATURES])
        w.writerow([time.strftime("%H:%M:%S"), mode, "%s %s:%s>%s:%s" % key, label, pred, *vec])


class Classifier:
    def __init__(self):
        self.model = Model(MODEL)
        self.mode = None
        self.mode_mtime = None
        self.last_check = 0
        self.warned = False
        self.flows = {}    # decided flows
        self.pending = {}  # flows still being watched
        self.counts = {c: 0 for c in CLASSES}
        self.ml_correct = 0
        self.ml_wrong = 0

    def refresh(self, now):
        """Check if the mode or the model changed, at most twice per second."""
        if now - self.last_check < 0.5:
            return
        self.last_check = now
        try:
            mtime = os.stat(MODEFILE).st_mtime_ns
        except OSError:
            mtime = 0
        if mtime != self.mode_mtime:
            self.mode_mtime = mtime
            self.mode = read_mode()
            self.flows.clear()
            self.pending.clear()
            emit(f"cls: mode {self.mode}")
        if self.model.reload():
            emit(f"cls: model loaded ({self.model.describe()})")
        if self.mode == "ml" and not self.model.ok and not self.warned:
            self.warned = True
            emit(f"cls: no model at {MODEL}, ml mode falls back to the rules")

    def decide(self, ip, key, ts):
        """Returns (class, reason), or None if we need to see more packets."""
        if self.mode == "rules":
            return classify_rules(ip), "rules"

        flow = self.pending.get(key)
        if flow is None:
            if len(self.pending) > 20000:
                self.pending.clear()
            flow = self.pending[key] = Flow(key[0])
        flow.add(ts, ip.len)
        if not flow.ready():
            return None
        del self.pending[key]

        vec = flow.vector()
        use_ml = self.mode == "ml" and self.model.ok
        if use_ml:
            cls, prob = self.model.predict(vec)
            reason = f"ml p={prob:.2f} n={len(flow.sizes)}"
        else:
            cls = classify_rules(ip)
            reason = f"rules n={len(flow.sizes)}"

        label = real_class(key)
        save_flow(self.mode, key, label, cls, vec)
        if use_ml and label:
            if cls == label:
                self.ml_correct += 1
            else:
                self.ml_wrong += 1
        return cls, reason

    def get_mark(self, pkt):
        from scapy.layers.inet import IP
        now = time.time()
        self.refresh(now)
        ip = IP(pkt.get_payload())
        key = flow_key(ip)
        if key in self.flows:
            return CLASSES[self.flows[key]][2]

        try:
            ts = pkt.get_timestamp() or now
        except AttributeError:
            ts = now
        result = self.decide(ip, key, ts)
        if result is None:
            return PENDING

        cls, reason = result
        if len(self.flows) > 50000:
            self.flows.clear()
        self.flows[key] = cls
        self.counts[cls] += 1
        label, dscp, mark = CLASSES[cls]
        proto, src, sport, dst, dport = key
        emit(f"{label:4} dscp={dscp:<2} {time.strftime('%H:%M:%S')} "
             f"{proto} {src}:{sport} > {dst}:{dport}  [{reason}]")
        return mark

    def handle(self, pkt):
        try:
            mark = self.get_mark(pkt)
        except Exception as e:
            # let the packet through, a bug here shouldn't cut the traffic
            emit(f"cls: error {type(e).__name__}: {e}")
            pkt.accept()
            return
        pkt.set_mark(mark)
        pkt.repeat()  # goes through the iptables rules again, now with the mark

    def write_stats(self):
        while True:
            time.sleep(1)
            with open(STATS, "w") as f:
                json.dump({c: {"flows": n} for c, n in self.counts.items()}, f)


def marked_packets():
    """Packets per class, read from the iptables counters."""
    names = {mark: cls for cls, (_, _, mark) in CLASSES.items()}
    names[PENDING] = "observing"
    out = subprocess.run(["iptables", "-t", "mangle", "-L", "FORWARD", "-n", "-v", "-x"],
                         capture_output=True, text=True).stdout
    packets = {}
    for line in out.splitlines()[2:]:
        fields = line.split()
        if len(fields) > 2 and fields[2] == "DSCP" and "mark match 0x" in line:
            mark = int(line.split("mark match 0x")[1].split()[0], 16)
            if mark in names:
                packets[names[mark]] = int(fields[0])
    return packets


class Metrics:
    def __init__(self, classifier):
        self.classifier = classifier

    def collect(self):
        from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
        c = self.classifier

        flows = CounterMetricFamily("qosi_cls_flows", "Flows classified per class",
                                    labels=["traffic_class"])
        for cls, n in c.counts.items():
            flows.add_metric([cls], n)
        yield flows

        marked = CounterMetricFamily("qosi_cls_marked_packets", "Packets marked per class",
                                     labels=["traffic_class"])
        for cls, n in marked_packets().items():
            marked.add_metric([cls], n)
        yield marked

        mode = GaugeMetricFamily("qosi_cls_mode", "Classifier mode (1 = active)", labels=["mode"])
        current = read_mode()
        for name in MODES:
            mode.add_metric([name], 1 if name == current else 0)
        yield mode

        decisions = CounterMetricFamily("qosi_cls_ml_decisions",
                                        "ML decisions checked against the true class",
                                        labels=["result"])
        decisions.add_metric(["correct"], c.ml_correct)
        decisions.add_metric(["wrong"], c.ml_wrong)
        yield decisions


def serve_metrics(collector):
    from prometheus_client import REGISTRY, start_http_server
    REGISTRY.register(collector)
    # after a restart the old process can still be using the port
    for _ in range(20):
        try:
            start_http_server(METRICS_PORT)
            return
        except OSError:
            time.sleep(0.5)


def daemon():
    from netfilterqueue import NetfilterQueue
    classifier = Classifier()
    threading.Thread(target=classifier.write_stats, daemon=True).start()
    serve_metrics(Metrics(classifier))
    classifier.refresh(time.time())
    emit(f"cls: classifier daemon started (mode {classifier.mode})")
    queue = NetfilterQueue()
    queue.bind(QUEUE, classifier.handle, max_len=4096)
    queue.run()


def daemon_running():
    return subprocess.run(["pgrep", "-f", "vnf.py daemon"], capture_output=True).returncode == 0


def mode(new=None):
    if new is None:
        print(read_mode())
        return
    if new not in MODES:
        sys.exit(f"mode must be one of {MODES}")
    if not daemon_running():
        on(new)
        return
    with open(MODEFILE, "w") as f:
        f.write(new)

    # clear conntrack so flows that are already running get classified again
    try:
        flushed = subprocess.run(["conntrack", "-F"], capture_output=True).returncode == 0
    except FileNotFoundError:
        flushed = False
    if not flushed:
        print("warning: conntrack not available, flows already running keep their class")
    if new == "ml" and not os.path.exists(MODEL):
        print(f"warning: no model at {MODEL}, run 'vnf.py train' (falls back to the rules)")
    emit(f"cls: switching to mode {new} (live)")
    print(f"mode {new}")


def train():
    data = sorted(glob.glob(os.path.join(ML_DIR, "data", "*.csv")))
    if os.path.exists(FLOWS_CSV):
        data.append(FLOWS_CSV)
    subprocess.run([sys.executable, os.path.join(ML_DIR, "train.py"), "--out", MODEL,
                    "--data", *data], check=True)


def logs():
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def print_live_accuracy():
    totals = {}
    with open(FLOWS_CSV, newline="") as f:
        for row in csv.DictReader(f):
            if row["label"]:
                ok, n = totals.get(row["mode"], (0, 0))
                totals[row["mode"]] = (ok + (row["label"] == row["pred"]), n + 1)
    for m, (ok, n) in totals.items():
        print(f"--- live accuracy in {m} mode: {ok}/{n} flows = {ok / n * 100:.1f}%")


def status():
    state = "running" if daemon_running() else "NOT running"
    print(f"--- mode: {read_mode()} (daemon {state})", flush=True)
    print("--- mangle rules (DSCP rules = packets per class, NFQUEUE = packets sent to Scapy)", flush=True)
    subprocess.run(["iptables", "-t", "mangle", "-L", "FORWARD", "-n", "-v", "-x"])

    print("--- flows classified by Scapy", flush=True)
    try:
        with open(STATS) as f:
            for cls, v in json.load(f).items():
                print(f"{cls:6} dscp={CLASSES[cls][1]:<2} flows={v['flows']}")
    except (OSError, ValueError):
        print("no stats yet")

    try:
        with open(MODEL_META) as f:
            meta = json.load(f)
        m = meta["metrics"]
        print(f"--- ml model: {meta['model']}, {m['train_flows']} training flows, holdout accuracy "
              f"{m['accuracy'] * 100:.1f}%, trained {m['trained_at']}")
    except (OSError, ValueError, KeyError):
        print("--- ml model: none")

    try:
        print_live_accuracy()
    except (OSError, KeyError):
        pass


if __name__ == "__main__":
    cmds = {"on": on, "off": off, "status": status, "mode": mode, "train": train,
            "logs": logs, "daemon": daemon}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on [rules|ml|collect] | off | status | mode [rules|ml|collect]"
                 " | train | logs")
    if sys.argv[1] in ("on", "mode"):
        cmds[sys.argv[1]](sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        cmds[sys.argv[1]]()
