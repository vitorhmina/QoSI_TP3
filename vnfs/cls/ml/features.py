"""Turns the first packets of a flow into the numbers the model uses.

IPs and ports are left out on purpose, or the model would just learn our addresses.

The model is already trained, but to classify a NEW flow it needs to measure that flow:
the time between packets and the rate only exist after several packets, so the
classifier waits for the first WINDOW packets (or MAX_WAIT seconds) before deciding.
Until then the packets of the flow go as best effort.
"""
import math

WINDOW = 8      # packets to look at before deciding
MAX_WAIT = 1.0  # seconds, slow flows are decided earlier

# The 13 features, in the order the model gets them:
#   protocol (3):  1 or 0, e.g. tcp=0 udp=1 icmp=0
#   sizes (6):     mean, standard deviation, min, max (bytes), share of small (<200 B)
#                  and large (>1000 B) packets
#   times (3):     mean, standard deviation and max of the time between packets (ms)
#   rate (1):      kbit/s
# e.g. the RTP call: udp, 200 B every 20 ms -> size_mean 200, iat_mean_ms 20, kbps 80
FEATURES = ["tcp", "udp", "icmp",
            "size_mean", "size_std", "size_min", "size_max", "frac_small", "frac_large",
            "iat_mean_ms", "iat_std_ms", "iat_max_ms", "kbps"]


class Flow:
    """A flow being watched: the arrival time and size of each of its first packets."""

    def __init__(self, proto):
        self.proto = proto
        self.times = []
        self.sizes = []

    def add(self, t, size):
        """Adds one packet."""
        self.times.append(t)
        self.sizes.append(size)

    def ready(self):
        """True when there are enough packets to decide: 8, or at least 2 after 1 s."""
        if len(self.sizes) >= WINDOW:
            return True
        return len(self.sizes) >= 2 and self.times[-1] - self.times[0] >= MAX_WAIT

    def vector(self):
        """The 13 features of this flow."""
        return vector(self.proto, self.times, self.sizes)


def mean_std(values):
    """Mean and standard deviation of a list of numbers."""
    mean = sum(values) / len(values)
    return mean, math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def vector(proto, times, sizes):
    """Computes the 13 features from the protocol, arrival times and sizes of the packets."""
    n = len(sizes)
    size_mean, size_std = mean_std(sizes)
    small = sum(s < 200 for s in sizes)
    large = sum(s > 1000 for s in sizes)

    # time between packets, in ms (e.g. times 0, 0.02, 0.04 -> gaps 20, 20)
    gaps = [(b - a) * 1000 for a, b in zip(times, times[1:])] or [0.0]
    gap_mean, gap_std = mean_std(gaps)

    # rate = bits / duration. The first packet is left out because the duration starts on it
    duration = times[-1] - times[0]
    kbps = 0.0
    if duration > 0:
        kbps = sum(sizes[1:]) * 8 / duration / 1000

    # same order as FEATURES
    return [
        float(proto == "tcp"), float(proto == "udp"), float(proto == "icmp"),
        round(size_mean, 1), round(size_std, 1), float(min(sizes)), float(max(sizes)),
        round(small / n, 3), round(large / n, 3),
        round(gap_mean, 3), round(gap_std, 3), round(max(gaps), 3),
        round(kbps, 1),
    ]
