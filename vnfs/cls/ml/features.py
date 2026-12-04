"""Turns the first packets of a flow into the numbers the model uses.

IPs and ports are left out on purpose, or the model would just learn our addresses.
"""
import math

WINDOW = 8      # packets to look at before deciding
MAX_WAIT = 1.0  # seconds, slow flows are decided earlier

FEATURES = ["tcp", "udp", "icmp",
            "size_mean", "size_std", "size_min", "size_max", "frac_small", "frac_large",
            "iat_mean_ms", "iat_std_ms", "iat_max_ms", "kbps"]


class Flow:
    def __init__(self, proto):
        self.proto = proto
        self.times = []
        self.sizes = []

    def add(self, t, size):
        self.times.append(t)
        self.sizes.append(size)

    def ready(self):
        if len(self.sizes) >= WINDOW:
            return True
        return len(self.sizes) >= 2 and self.times[-1] - self.times[0] >= MAX_WAIT

    def vector(self):
        return vector(self.proto, self.times, self.sizes)


def mean_std(values):
    mean = sum(values) / len(values)
    return mean, math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def vector(proto, times, sizes):
    n = len(sizes)
    size_mean, size_std = mean_std(sizes)
    small = sum(s < 200 for s in sizes)
    large = sum(s > 1000 for s in sizes)

    # time between packets, in ms
    gaps = [(b - a) * 1000 for a, b in zip(times, times[1:])] or [0.0]
    gap_mean, gap_std = mean_std(gaps)

    duration = times[-1] - times[0]
    kbps = 0.0
    if duration > 0:
        kbps = sum(sizes[1:]) * 8 / duration / 1000

    return [
        float(proto == "tcp"), float(proto == "udp"), float(proto == "icmp"),
        round(size_mean, 1), round(size_std, 1), float(min(sizes)), float(max(sizes)),
        round(small / n, 3), round(large / n, 3),
        round(gap_mean, 3), round(gap_std, 3), round(max(gaps), 3),
        round(kbps, 1),
    ]
