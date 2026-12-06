"""Generates fake flows to train the model.

Every function below returns the protocol, times and sizes of the first n packets of a flow.
There are different kinds of traffic for each class, because if VoIP was always ICMP and video
always UDP the model would only learn the protocol.

Why fake flows: training needs thousands of flows with the right answer, and recording
them all in the lab would take hours. So we generate flows that behave like the real ones
(packet sizes and times), plus the flows we did record in the lab (data/*.csv).

Each class has several kinds of traffic, some with other protocols (video over TCP,
bulk over UDP like QUIC), so the model has to look at how the flow behaves.
"""
import math
import random

from features import MAX_WAIT, WINDOW, vector

TCP_SIZES = (1500, 1492, 1452)  # full TCP packets with common MTUs


def jitter(rng, value, amount):
    """value with a small random change (amount 0.05 = about 5 %), like in a real network."""
    return max(1e-5, value * (1 + rng.gauss(0, amount)))


def packets(rng, n, next_size, next_gap, start=None):
    """Makes n packets: next_size() gives each size and next_gap() the time until the next one.
    start = packets that come first (e.g. the TCP handshake)."""
    if start:
        times, sizes = list(start[0]), list(start[1])
    else:
        times, sizes = [0.0], [next_size()]
    while len(sizes) < n:
        times.append(times[-1] + next_gap())
        sizes.append(next_size())
    return times[:n], sizes[:n]


def tcp_handshake(rng):
    """The first 2 small packets of a TCP connection (SYN and ACK), one round trip apart."""
    rtt = rng.uniform(0.005, 0.08)
    return [0.0, rtt], [60, 52], rtt


# VoIP

def voip_rtp(rng, n):
    """An RTP call: small packets at a fixed interval, over UDP."""
    # (time between packets, packet size) of common codecs, None = variable size like Opus
    gap, size = rng.choice([(0.02, 200), (0.01, 120), (0.02, 60), (0.02, None), (0.03, 280)])
    times, sizes = packets(rng, n,
                           lambda: size or rng.randint(90, 190),
                           lambda: jitter(rng, gap, 0.05))
    return "udp", times, sizes


def voip_ping(rng, n):
    """Pings: same size every time, at a fixed interval, ICMP."""
    size = rng.choice([84, 128, 200, 528, 1028, 1228, 1428])
    gap = rng.choice([0.01, 0.02, 0.05, 0.2, 1.0])
    times, sizes = packets(rng, n, lambda: size, lambda: jitter(rng, gap, 0.02))
    return "icmp", times, sizes


# video

def video_constant(rng, n):
    """Video at a constant rate like iperf3 (0.5 to 20 Mbit/s), large packets, UDP."""
    rate = rng.uniform(0.5, 20) * 1e6
    size = rng.choice([1344, 1428, 1476, 1488, 1500])
    start = None
    if rng.random() < 0.5:
        # iperf3 sends a small packet first and waits for the reply
        start = ([0.0, rng.uniform(0.005, 0.08)], [32, size])
    times, sizes = packets(rng, n, lambda: size, lambda: jitter(rng, size * 8 / rate, 0.1), start)
    return "udp", times, sizes


def video_frames(rng, n, rate, fps, mtu, start=None):
    """Each frame is a burst of packets, then nothing until the next frame."""
    times, sizes = [], []
    t = 0.0
    if start:
        times, sizes = list(start[0]), list(start[1])
        t = times[-1] + rng.uniform(0, 1 / fps)
    frame_size = rate / 8 / fps
    while len(sizes) < n:
        frame = max(200, int(rng.gauss(frame_size, frame_size * 0.3)))
        for k in range(math.ceil(frame / mtu)):
            times.append(t + k * rng.uniform(5e-5, 3e-4))
            sizes.append(min(mtu, frame - k * mtu) + 40)
        t += jitter(rng, 1 / fps, 0.05)
    return times[:n], sizes[:n]


def video_rtp(rng, n):
    """Real video over UDP: bursts of packets, one burst per frame."""
    rate = rng.uniform(1, 10) * 1e6
    fps = rng.choice([24, 25, 30, 60])
    mtu = rng.choice([800, 1000, 1200, 1400])
    times, sizes = video_frames(rng, n, rate, fps, mtu)
    return "udp", times, sizes


def video_live_upload(rng, n):
    """Video sent over TCP (like a live stream upload): handshake, then frames."""
    times, sizes, rtt = tcp_handshake(rng)
    times += [rtt + 1e-4, 2 * rtt + 1e-4]
    sizes += [rng.randint(100, 600), rng.randint(100, 600)]
    rate = rng.uniform(1, 8) * 1e6
    fps = rng.choice([25, 30])
    times, sizes = video_frames(rng, n, rate, fps, 1448, (times, sizes))
    return "tcp", times, sizes


# bulk

def bulk_tcp(rng, n):
    """A TCP download: bursts of full packets, with pauses while it waits for the ACKs."""
    times, sizes, rtt = tcp_handshake(rng)
    if rng.random() < 0.6:
        # iperf3 identifies the test with a small packet
        times.append(rtt + 1e-4)
        sizes.append(89)
    size = rng.choice(TCP_SIZES)
    gap = size * 8 / (rng.uniform(5, 100) * 1e6)
    pause = 0.0
    while len(sizes) < n:
        for _ in range(rng.randint(2, 10)):
            times.append(times[-1] + pause + jitter(rng, gap, 0.3))
            sizes.append(size)
            pause = 0.0
        pause = rng.uniform(0, rtt)  # waiting for ACKs
    return "tcp", times[:n], sizes[:n]


def bulk_tcp_limited(rng, n):
    """A TCP download limited to 1-10 Mbit/s."""
    times, sizes, rtt = tcp_handshake(rng)
    size = rng.choice(TCP_SIZES)
    rate = rng.uniform(1, 10) * 1e6
    pause = rtt
    while len(sizes) < n:
        burst = rng.randint(1, 8)
        for _ in range(burst):
            times.append(times[-1] + pause + rng.uniform(2e-5, 2e-4))
            sizes.append(size)
            pause = 0.0
        pause = jitter(rng, burst * size * 8 / rate, 0.2)
    return "tcp", times[:n], sizes[:n]


def bulk_small_requests(rng, n):
    """Small irregular TCP requests (like web pages or control connections)."""
    start_times, start_sizes, rtt = tcp_handshake(rng)
    times, sizes = packets(rng, n,
                           lambda: rng.choice([52, 52, 52, rng.randint(60, 700)]),
                           lambda: rng.expovariate(1 / rng.uniform(rtt, 0.5)),
                           (start_times, start_sizes))
    return "tcp", times, sizes


def bulk_quic(rng, n):
    """A download over UDP, like QUIC: so the model can't just say "UDP = video"."""
    size = rng.randint(1252, 1350)
    gap = size * 8 / (rng.uniform(5, 80) * 1e6)

    def next_size():
        return size if rng.random() > 0.1 else rng.randint(60, 120)

    def next_gap():
        if rng.random() < 0.7:
            return rng.uniform(1e-5, 2e-4)
        return rng.uniform(gap, 30 * gap)

    times, sizes = packets(rng, n, next_size, next_gap)
    return "udp", times, sizes


# the number is how often each one is picked
# e.g. voip: 2 out of 3 flows are RTP calls and 1 out of 3 are pings
PROFILES = {
    "voip": [(voip_rtp, 2), (voip_ping, 1)],
    "video": [(video_constant, 2), (video_rtp, 1), (video_live_upload, 1)],
    "bulk": [(bulk_tcp, 2), (bulk_tcp_limited, 1), (bulk_small_requests, 1), (bulk_quic, 1)],
}


def packets_seen(times):
    """How many packets the classifier would have when it decides (same rule as Flow.ready)."""
    for i in range(1, len(times)):
        if times[i] - times[0] >= MAX_WAIT:
            return i + 1
    return WINDOW


def generate(count, seed=1):
    """Returns count flows of each class, as (class, features)."""
    # the same seed always gives the same flows, so the results can be repeated
    rng = random.Random(seed)
    rows = []
    for label, profiles in PROFILES.items():
        functions, weights = zip(*profiles)
        for _ in range(count):
            make_flow = rng.choices(functions, weights)[0]
            proto, times, sizes = make_flow(rng, WINDOW)
            n = packets_seen(times)  # keep only what the classifier would see
            rows.append((label, vector(proto, times[:n], sizes[:n])))
    return rows
