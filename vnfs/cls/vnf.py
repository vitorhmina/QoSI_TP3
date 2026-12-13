#!/usr/bin/env python3
"""Classifier VNF: picks a class for each new flow and marks its packets with a DSCP.

Modes:
  rules    looks at the protocol of the first packet
  ml       looks at the first packets of the flow and asks the model in ml/
  collect  same as rules, but saves every flow so the model can be trained with it

How it works:
  - the DSCP is a field in the IP header that says how important the packet is.
    This VNF writes it (EF 46 = voip, AF31 26 = video, BE 0 = bulk) and the policer reads it.
  - the "mark" is a number the kernel attaches to a packet only inside this VNF
    (1 voip, 2 video, 3 bulk, 4 still deciding). It is how Python tells iptables its decision.
  - the "connmark" is the same number kept in the conntrack entry of the connection,
    so the next packets of the same flow get their class without going to Python.
  - NFQUEUE hands a packet to this Python program (the daemon) and waits for its answer.
    Only the first packet of each flow goes there (in ml mode, the first few).

The iptables rules (mangle table, FORWARD chain, packets coming in on eth0), in order:
  R1. mark 0          -> CONNMARK --restore-mark  get the mark saved in the connection, if any
  R2. mark 1, 2 or 3  -> save it in the connection, write the DSCP, ACCEPT
  R3. mark 4          -> DSCP 0, ACCEPT (still watching the flow, nothing saved)
  R4. anything else   -> NFQUEUE 1 (to the daemon), or straight through if it isn't running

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

# the ML code is in the ml/ folder next to this file
ML_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ml")
sys.path.insert(0, ML_DIR)  # so Python can import features.py and model.py from there
from features import FEATURES, Flow
from model import Model

LOGFILE = "/var/log/cls.log"
STATS = "/var/log/cls.stats.json"     # flows per class, shown by "status"
MODEFILE = "/var/log/cls.mode"        # the current mode, the daemon reads it from here
FLOWS_CSV = "/var/log/cls.flows.csv"  # every flow decided in ml/collect mode (training data)
MODEL = os.path.join(ML_DIR, "model.joblib")            # the trained model (made by ml/train.py)
MODEL_META = os.path.join(ML_DIR, "model.meta.json")    # info about it (accuracy, date...)

IN_IF = "eth0"  # only classify the traffic coming in from the firewall
QUEUE = 1       # NFQUEUE number, the same in the iptables rule and in the daemon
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
# (the classes are never decided from the IP)
SERVERS = {"10.0.20.10": "voip", "10.0.20.20": "video", "10.0.20.30": "bulk"}

# several threads write to the log, the lock stops their lines from getting mixed
log_lock = threading.Lock()


def emit(line):
    """Writes a line to the log file and to the container output (docker logs)."""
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
    """Runs one iptables command in the mangle table (the table for changing packets)."""
    subprocess.run(["iptables", "-t", "mangle", *args], check=True)


def off():
    """Deletes the marking rules and stops the daemon: packets pass with no DSCP."""
    subprocess.run(["iptables", "-t", "mangle", "-F", "FORWARD"], capture_output=True)
    subprocess.run(["pkill", "-f", "vnf.py daemon"], capture_output=True)
    emit("cls: off")


def on(mode=None):
    """Writes the rules R1-R4 and starts the daemon in the given mode (rules by default)."""
    mode = mode or os.environ.get("CLS_MODE", "rules")
    if mode not in MODES:
        sys.exit(f"mode must be one of {MODES}")
    subprocess.run(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=True, capture_output=True)
    off()  # start from a clean state
    with open(MODEFILE, "w") as f:  # the daemon reads the mode from this file
        f.write(mode)

    # every rule starts with: append to FORWARD, only packets coming in on eth0
    base = ["-A", "FORWARD", "-i", IN_IF]

    # R1: flows we already know get their mark back from conntrack
    ipt(*base, "-m", "mark", "--mark", "0", "-j", "CONNMARK", "--restore-mark")

    # R2, once for each class: e.g. mark 1 -> save it in the connection, DSCP 46, accept
    for _, dscp, mark in CLASSES.values():
        match = ["-m", "mark", "--mark", str(mark)]
        ipt(*base, *match, "-j", "CONNMARK", "--save-mark")
        ipt(*base, *match, "-j", "DSCP", "--set-dscp", str(dscp))
        ipt(*base, *match, "-j", "ACCEPT")

    # R3: undecided flows go as best effort. The mark isn't saved, so the next packet is checked again
    ipt(*base, "-m", "mark", "--mark", str(PENDING), "-j", "DSCP", "--set-dscp", "0")
    ipt(*base, "-m", "mark", "--mark", str(PENDING), "-j", "ACCEPT")

    # R4: everything else goes to the daemon, or straight through if it isn't running
    # (--queue-bypass: a stopped daemon never cuts the traffic)
    ipt(*base, "-j", "NFQUEUE", "--queue-num", str(QUEUE), "--queue-bypass")

    # start this same file again as "vnf.py daemon", in the background
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "daemon"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    emit(f"cls: classification active (Scapy + NFQUEUE, mode {mode})")


def read_mode():
    """Returns the mode written in MODEFILE (rules if there is none)."""
    try:
        with open(MODEFILE) as f:
            return f.read().strip()
    except OSError:
        return "rules"


def classify_rules(ip):
    """The rules: decides the class of a flow from its first packet (opened by Scapy)."""
    from scapy.layers.inet import ICMP, UDP
    if ip.haslayer(ICMP):
        return "voip"  # pings to the VoIP server (the firewall only lets c-voip's through)
    if ip.haslayer(UDP):
        # a real call: RTP (version 2) to a port in the usual RTP range
        data = bytes(ip[UDP].payload)
        # the RTP header has 12 bytes and its first 2 bits are the version, always 2
        is_rtp = len(data) >= 12 and data[0] >> 6 == 2
        if is_rtp and 16384 <= ip[UDP].dport <= 32767:
            return "voip"
        return "video"  # any other UDP
    return "bulk"  # TCP and the rest


def flow_key(ip):
    """Identifies the connection of a packet: (protocol, src IP, src port, dst IP, dst port)."""
    from scapy.layers.inet import ICMP, TCP, UDP
    if ip.haslayer(TCP):
        return ("tcp", ip.src, ip[TCP].sport, ip.dst, ip[TCP].dport)
    if ip.haslayer(UDP):
        return ("udp", ip.src, ip[UDP].sport, ip.dst, ip[UDP].dport)
    if ip.haslayer(ICMP):
        return ("icmp", ip.src, ip[ICMP].id or 0, ip.dst, 0)  # ping has no ports, use its id
    return (str(ip.proto), ip.src, 0, ip.dst, 0)


def real_class(key):
    """The true class of a flow, from its server. Only used to measure the accuracy."""
    proto, _, _, dst, _ = key
    cls = SERVERS.get(dst, "")
    # video is always UDP here, the TCP connection is just iperf3 control
    if cls == "video" and proto == "tcp":
        return "bulk"
    return cls


def save_flow(mode, key, label, pred, vec):
    """Adds a flow to FLOWS_CSV: true class, predicted class and its 13 features."""
    is_new = not os.path.exists(FLOWS_CSV)
    with open(FLOWS_CSV, "a", newline="") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["time", "mode", "flow", "label", "pred", *FEATURES])  # header
        w.writerow([time.strftime("%H:%M:%S"), mode, "%s %s:%s>%s:%s" % key, label, pred, *vec])


class Classifier:
    """The state of the daemon, kept between packets. handle() is called for each queued packet."""

    def __init__(self):
        self.model = Model(MODEL)
        self.mode = None
        self.mode_mtime = None  # when MODEFILE was last changed
        self.last_check = 0
        self.warned = False
        self.flows = {}    # decided flows
        self.pending = {}  # flows still being watched
        self.counts = {c: 0 for c in CLASSES}  # flows per class, for Grafana
        self.ml_correct = 0
        self.ml_wrong = 0

    def refresh(self, now):
        """Check if the mode or the model changed, at most twice per second."""
        if now - self.last_check < 0.5:
            return
        self.last_check = now
        try:
            mtime = os.stat(MODEFILE).st_mtime_ns  # last time the file was written
        except OSError:
            mtime = 0
        if mtime != self.mode_mtime:
            # "vnf.py mode X" wrote a new mode: use it and forget the old decisions
            self.mode_mtime = mtime
            self.mode = read_mode()
            self.flows.clear()
            self.pending.clear()
            emit(f"cls: mode {self.mode}")
        if self.model.reload():  # loads the model again if "train" made a new one
            emit(f"cls: model loaded ({self.model.describe()})")
        if self.mode == "ml" and not self.model.ok and not self.warned:
            self.warned = True
            emit(f"cls: no model at {MODEL}, ml mode falls back to the rules")

    def decide(self, ip, key, ts):
        """Returns (class, reason), or None if we need to see more packets."""
        # rules mode: decide right away, on the first packet
        if self.mode == "rules":
            return classify_rules(ip), "rules"

        # ml and collect modes: collect the first packets of the flow
        flow = self.pending.get(key)
        if flow is None:  # first packet of this flow
            if len(self.pending) > 20000:
                self.pending.clear()  # so the memory can't grow forever
            flow = self.pending[key] = Flow(key[0])
        flow.add(ts, ip.len)  # keep its time and size
        if not flow.ready():  # fewer than 8 packets (and less than 1 s): keep watching
            return None
        del self.pending[key]

        vec = flow.vector()  # the 13 features (sizes, times between packets, rate...)
        use_ml = self.mode == "ml" and self.model.ok
        if use_ml:
            cls, prob = self.model.predict(vec)  # e.g. ("voip", 0.98)
            reason = f"ml p={prob:.2f} n={len(flow.sizes)}"
        else:
            cls = classify_rules(ip)  # collect mode, or ml with no model
            reason = f"rules n={len(flow.sizes)}"

        # check the decision against the true class and save the flow (training data)
        label = real_class(key)
        save_flow(self.mode, key, label, cls, vec)
        if use_ml and label:
            if cls == label:
                self.ml_correct += 1
            else:
                self.ml_wrong += 1
        return cls, reason

    def get_mark(self, pkt):
        """Returns the mark for a queued packet: 1/2/3 for its class, or 4 if still watching."""
        from scapy.layers.inet import IP
        now = time.time()
        self.refresh(now)
        ip = IP(pkt.get_payload())  # Scapy opens the raw bytes of the packet
        key = flow_key(ip)
        if key in self.flows:  # already decided (packets that came before the connmark was saved)
            return CLASSES[self.flows[key]][2]

        try:
            ts = pkt.get_timestamp() or now  # when the kernel received the packet
        except AttributeError:
            ts = now
        result = self.decide(ip, key, ts)
        if result is None:
            return PENDING

        cls, reason = result
        if len(self.flows) > 50000:
            self.flows.clear()  # so the memory can't grow forever
        self.flows[key] = cls
        self.counts[cls] += 1
        label, dscp, mark = CLASSES[cls]  # e.g. "voip" -> ("EF", 46, 1)
        proto, src, sport, dst, dport = key
        # e.g. "EF   dscp=46 10:00:01 udp 10.0.1.10:47168 > 10.0.20.10:20000  [rules]"
        emit(f"{label:4} dscp={dscp:<2} {time.strftime('%H:%M:%S')} "
             f"{proto} {src}:{sport} > {dst}:{dport}  [{reason}]")
        return mark

    def handle(self, pkt):
        """Called by NetfilterQueue for every packet in queue 1."""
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
        """Thread: writes the flows per class to STATS every second (for "status")."""
        while True:
            time.sleep(1)
            with open(STATS, "w") as f:
                json.dump({c: {"flows": n} for c, n in self.counts.items()}, f)


def marked_packets():
    """Packets per class, read from the iptables counters."""
    names = {mark: cls for cls, (_, _, mark) in CLASSES.items()}  # {1: "voip", 2: "video", 3: "bulk"}
    names[PENDING] = "observing"
    out = subprocess.run(["iptables", "-t", "mangle", "-L", "FORWARD", "-n", "-v", "-x"],
                         capture_output=True, text=True).stdout
    packets = {}
    for line in out.splitlines()[2:]:
        fields = line.split()
        # the DSCP rules count the marked packets; their line shows the mark, e.g. "mark match 0x1"
        if len(fields) > 2 and fields[2] == "DSCP" and "mark match 0x" in line:
            mark = int(line.split("mark match 0x")[1].split()[0], 16)
            if mark in names:
                packets[names[mark]] = int(fields[0])
    return packets


class Metrics:
    """Prometheus calls collect() every time it reads the metrics (every second)."""

    def __init__(self, classifier):
        self.classifier = classifier

    def collect(self):
        from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
        c = self.classifier

        # flows classified per class
        flows = CounterMetricFamily("qosi_cls_flows", "Flows classified per class",
                                    labels=["traffic_class"])
        for cls, n in c.counts.items():
            flows.add_metric([cls], n)
        yield flows

        # packets marked per class
        marked = CounterMetricFamily("qosi_cls_marked_packets", "Packets marked per class",
                                     labels=["traffic_class"])
        for cls, n in marked_packets().items():
            marked.add_metric([cls], n)
        yield marked

        # current mode: 1 for the active one, 0 for the others
        mode = GaugeMetricFamily("qosi_cls_mode", "Classifier mode (1 = active)", labels=["mode"])
        current = read_mode()
        for name in MODES:
            mode.add_metric([name], 1 if name == current else 0)
        yield mode

        # right and wrong ML decisions (for the accuracy panel)
        decisions = CounterMetricFamily("qosi_cls_ml_decisions",
                                        "ML decisions checked against the true class",
                                        labels=["result"])
        decisions.add_metric(["correct"], c.ml_correct)
        decisions.add_metric(["wrong"], c.ml_wrong)
        yield decisions


def serve_metrics(collector):
    """Starts a small web server on port 9100 with the metrics for Prometheus."""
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
    """The background process started by on(): receives the queued packets and marks them."""
    from netfilterqueue import NetfilterQueue
    classifier = Classifier()
    threading.Thread(target=classifier.write_stats, daemon=True).start()
    serve_metrics(Metrics(classifier))
    classifier.refresh(time.time())  # read the mode
    emit(f"cls: classifier daemon started (mode {classifier.mode})")
    queue = NetfilterQueue()
    # every packet sent to queue 1 by rule R4 calls classifier.handle (at most 4096 waiting)
    queue.bind(QUEUE, classifier.handle, max_len=4096)
    queue.run()  # wait for packets, forever


def daemon_running():
    """True if a "vnf.py daemon" process exists."""
    return subprocess.run(["pgrep", "-f", "vnf.py daemon"], capture_output=True).returncode == 0


def mode(new=None):
    """Shows the mode, or changes it while the traffic is running (no restart)."""
    if new is None:
        print(read_mode())
        return
    if new not in MODES:
        sys.exit(f"mode must be one of {MODES}")
    if not daemon_running():
        on(new)
        return
    with open(MODEFILE, "w") as f:  # the daemon sees the change in refresh()
        f.write(new)

    # clear conntrack so flows that are already running get classified again
    # (otherwise they keep the connmark of the old mode)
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
    """Trains a new model with the lab data in ml/data/ plus the flows saved in collect mode."""
    data = sorted(glob.glob(os.path.join(ML_DIR, "data", "*.csv")))
    if os.path.exists(FLOWS_CSV):
        data.append(FLOWS_CSV)
    # the daemon loads the new model by itself (Model.reload)
    subprocess.run([sys.executable, os.path.join(ML_DIR, "train.py"), "--out", MODEL,
                    "--data", *data], check=True)


def logs():
    """Shows the last 20 log lines and keeps following the file."""
    subprocess.run(["tail", "-n", "20", "-F", LOGFILE])


def print_live_accuracy():
    """Right decisions / flows, per mode, from FLOWS_CSV."""
    totals = {}
    with open(FLOWS_CSV, newline="") as f:
        for row in csv.DictReader(f):
            if row["label"]:
                ok, n = totals.get(row["mode"], (0, 0))
                totals[row["mode"]] = (ok + (row["label"] == row["pred"]), n + 1)
    for m, (ok, n) in totals.items():
        print(f"--- live accuracy in {m} mode: {ok}/{n} flows = {ok / n * 100:.1f}%")


def status():
    """Shows the mode, the rules with their counters, flows per class, the model and the accuracy."""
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
    # "python3 vnf.py on ml" runs on("ml"), "python3 vnf.py status" runs status(), and so on
    cmds = {"on": on, "off": off, "status": status, "mode": mode, "train": train,
            "logs": logs, "daemon": daemon}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit("Usage: vnf.py on [rules|ml|collect] | off | status | mode [rules|ml|collect]"
                 " | train | logs")
    if sys.argv[1] in ("on", "mode"):
        cmds[sys.argv[1]](sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        cmds[sys.argv[1]]()
