#!/usr/bin/env python3
"""Real VoIP traffic: an RTP stream like a G.711 call, echoed back to measure the latency.

  server               on srv-voip, sends every packet back (exits if one is already running)
  client DEST [opts]   on c-voip, sends RTP packets and prints the round trip time of each one

The client prints the same lines as ping, so the test scripts read it the same way:
  [1765000000.123456] 172 bytes from 10.0.20.10: seq=1 time=21.3 ms
  ...
  1750 packets transmitted, 1750 received, 0% packet loss, time 35000ms
  rtt min/avg/max/mdev = 20.4/21.1/25.0/0.6 ms

The times come from the monotonic clock, so they never go backwards when the machine's clock
jumps (that broke the latency graph on WSL).

How the RTT is measured: the client writes its own sequence number and the send time
inside the "audio" of each packet, the server sends the packet back unchanged, and the
client computes now - send time when it comes back.

Why RTP: a real call is RTP over UDP, so the classifier has to recognise it as one
(version 2 in the first byte, destination port in the RTP range).

Usage: python3 tests/rtp.py server
       python3 tests/rtp.py client 10.0.20.10 [-i 0.02] [-w 35 | -c 3] [-D] [-O]
"""
import argparse
import math
import random
import signal
import socket
import struct
import sys
import threading
import time

PORT = 20000          # even port inside the usual RTP range (16384-32767)
PAYLOAD = 160         # 20 ms of G.711 audio at 8000 samples/s
RTP_HEADER = 12       # so each packet is 172 bytes of UDP data, 200 bytes on the wire
GRACE = 1.0           # seconds to wait for the last replies before the summary
# G.711: 200 bytes x 50 packets per second x 8 = 80 kbit/s per call


def server(port):
    """Echo server: sends every packet back to whoever sent it, forever."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind(("", port))
    except OSError:
        return  # another server is already answering on this port
    while True:
        data, addr = s.recvfrom(2048)
        s.sendto(data, addr)


def rtp_packet(seq, ssrc):
    """One RTP packet: 12-byte header + 160 bytes of "audio" (our sequence number and send time)."""
    # version 2, no padding/extension/CSRC, payload type 0 (G.711 PCMU)
    # 0x80 = 10000000: the first 2 bits (10) are the version, 2 (what the classifier checks)
    # then the sequence number, the timestamp (160 samples per packet) and the call id (ssrc)
    header = struct.pack("!BBHII", 0x80, 0, seq & 0xFFFF, (seq * PAYLOAD) & 0xFFFFFFFF, ssrc)
    # our own sequence number and send time go in the "audio", the server sends them back
    body = struct.pack("!Id", seq, time.monotonic())
    return header + body + bytes(PAYLOAD - len(body))


def client(a):
    """Sends a packet every a.i seconds and prints the RTT of each reply (two threads:
    the main one sends, receive() reads the replies)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.2)
    ssrc = random.getrandbits(32)
    wall0, mono0 = time.time(), time.monotonic()
    sent = {}            # seq -> send time, until the reply arrives
    # monotonic = a clock that never goes back, even if the machine's clock is changed
    rtts = []
    lock = threading.Lock()
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())

    def receive():
        """Thread: reads the replies until the end (plus GRACE seconds for the last ones)."""
        while not (done.is_set() and (not sent or time.monotonic() > stop_at[0])):
            try:
                data, _ = s.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            now = time.monotonic()
            if len(data) < RTP_HEADER + 12:
                continue
            # our sequence number and send time, right after the RTP header
            seq, t_sent = struct.unpack("!Id", data[RTP_HEADER:RTP_HEADER + 12])
            with lock:
                if sent.pop(seq, None) is None:
                    continue  # unknown or repeated reply
            rtt = (now - t_sent) * 1000
            rtts.append(rtt)
            stamp = f"[{wall0 + (now - mono0):.6f}] " if a.D else ""
            # same format as ping, so the test scripts read both the same way
            print(f"{stamp}{len(data)} bytes from {a.dest}: seq={seq} time={rtt:.3f} ms", flush=True)

    stop_at = [float("inf")]
    t = threading.Thread(target=receive, daemon=True)
    t.start()

    # the main thread sends, until -c packets, -w seconds, Ctrl+C or SIGTERM
    seq = 0
    next_send = time.monotonic()
    end = mono0 + a.w if a.w else float("inf")
    try:
        while not done.is_set() and (not a.c or seq < a.c) and time.monotonic() < end:
            seq += 1
            with lock:
                sent[seq] = time.monotonic()
                late = [n for n, ts in sent.items() if a.O and time.monotonic() - ts > GRACE]
                for n in late:
                    sent[n] = math.inf  # print it once only
            for n in late:
                print(f"no answer yet for seq={n}", flush=True)
            s.sendto(rtp_packet(seq, ssrc), (a.dest, a.port))
            # the next send time comes from the planned one, not from now,
            # so the interval stays exactly a.i and delays don't add up
            next_send += a.i
            delay = next_send - time.monotonic()
            if delay > 0:
                done.wait(delay)
    except KeyboardInterrupt:
        pass
    stop_at[0] = time.monotonic() + GRACE
    done.set()
    t.join(GRACE + 0.5)
    s.close()

    # the summary, like ping's
    received = len(rtts)
    loss = 100 * (seq - received) / seq if seq else 0
    elapsed = int((time.monotonic() - mono0) * 1000)
    print(f"\n--- {a.dest} rtp statistics ---")
    print(f"{seq} packets transmitted, {received} received, {loss:.4g}% packet loss, time {elapsed}ms")
    if rtts:
        avg = sum(rtts) / received
        # mdev = standard deviation of the RTTs
        mdev = math.sqrt(sum((r - avg) ** 2 for r in rtts) / received)
        print(f"rtt min/avg/max/mdev = {min(rtts):.3f}/{avg:.3f}/{max(rtts):.3f}/{mdev:.3f} ms")
    return 0 if received else 1


def main():
    ap = argparse.ArgumentParser(description="RTP (G.711-like) VoIP stream with round trip times")
    sub = ap.add_subparsers(dest="mode", required=True)
    sv = sub.add_parser("server")
    sv.add_argument("--port", type=int, default=PORT)
    cl = sub.add_parser("client")
    cl.add_argument("dest")
    cl.add_argument("--port", type=int, default=PORT)
    cl.add_argument("-i", type=float, default=0.02, help="seconds between packets (default 0.02)")
    cl.add_argument("-w", type=float, help="stop after this many seconds")
    cl.add_argument("-c", type=int, help="stop after this many packets")
    cl.add_argument("-D", action="store_true", help="print a timestamp before each reply")
    cl.add_argument("-O", action="store_true", help="also print the packets with no reply")
    a = ap.parse_args()
    if a.mode == "server":
        server(a.port)
    else:
        try:
            sys.exit(client(a))
        except BrokenPipeError:
            sys.exit(0)


if __name__ == "__main__":
    main()
