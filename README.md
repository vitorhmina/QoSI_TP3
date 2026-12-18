# QoS with Virtual Network Functions

QoS system built from VNFs on an emulated network in [CORE](https://github.com/coreemu/core). Client traffic goes through a chain of four Docker containers (firewall, classifier, policer/scheduler and monitor) before reaching the servers, and we measure what that does to latency, jitter, throughput and loss when the network is congested.

Practical assignment 3 for Qualidade de Serviço na Internet, MSc in Informatics Engineering, University of Minho, 2026/2027 (group 9).

![Logical network diagram](docs/readme/network_diagram.svg)

## Topology

Clients and an attacker (`atk`) are on the left, servers on the right. The `r2`–`s2` link is limited to 20 Mbit/s and is where congestion happens; `r1`–`s1` adds 10 ms of delay. Traffic can go through the VNF chain or over a direct bypass link between the routers, so we can compare both.

| Segment | Network | Nodes |
| --- | --- | --- |
| Clients (s1) | 10.0.1.0/24 | c-voip .10 · c-video .20 · c-bulk .30 · atk .66 · r1 .1 |
| Servers (s2) | 10.0.20.0/24 | srv-voip .10 · srv-video .20 · srv-bulk .30 · r2 .1 |
| VNF chain | 10.0.100.0/30 … 10.0.100.16/30 | r1 → fw → cls → pol → mon → r2 |
| Bypass | 10.0.200.0/30 | r1 ↔ r2 |

Routing is static and needs no setup: r1 and r2 get their routes from CORE's StaticRoute service in the topology, and each VNF sets its own two routes when it starts (`vnfs/base/chain-routes.sh`). Traffic goes through the chain as soon as the session starts.

## VNFs

| # | VNF | Function | How |
| --- | --- | --- | --- |
| 1 | `vnf-fw` | Access control | Stateful whitelist with `iptables`, everything else dropped; allowed/dropped flows logged through NFLOG |
| 2 | `vnf-cls` | Classification | Scapy gets new flows via NFQUEUE and decides the class, either by rules or with an ML model (see below); the decision is saved with `CONNMARK` and `iptables` sets the DSCP on the rest of the flow |
| 3 | `vnf-pol` | Policing and scheduling | `tc` HTB at 19 Mbit/s with a guaranteed rate, ceiling and priority per class (`pfifo` for VoIP/video, `fq_codel` for bulk) |
| 4 | `vnf-mon` | Monitoring | Counts packets per DSCP class after the chain and writes a CSV every second |

The policer shapes slightly below the 20 Mbit/s link so the queue forms in `vnf-pol`, where it can be prioritised, instead of in the router.

| Class | Traffic | Generated with | DSCP | HTB rate / ceil | Priority |
| --- | --- | --- | --- | --- | --- |
| VoIP | real-time | RTP over UDP (`tests/rtp.py`) | EF (46) | 1 / 19 Mbit/s | 0 |
| Video | streaming | `iperf3` UDP | AF31 (26) | 13 / 19 Mbit/s | 1 |
| Bulk | best effort | `iperf3` TCP | DF (0) | 5 / 19 Mbit/s | 2 |

When the link is full, bulk gives way to video but always keeps about 25 % of it, which is what [Cisco recommends](https://www3-realm.cisco.com/en/US/docs/solutions/Enterprise/WAN_and_MAN/QoS_SRND/WANQoS.html) for best effort traffic. The bulk ceiling can be lowered with `BULK_CEIL` (e.g. `12mbit`) to police it harder.

## How it works

### The path of a packet

Each VNF is a Docker container with two interfaces: `eth0` towards the clients and `eth1` towards the servers. A packet from `c-voip` to `srv-voip` goes `r1 → fw → cls → pol → mon → r2`, and each VNF forwards it like a router.

When CORE starts a VNF, its `entrypoint.sh` sets the two routes (`chain-routes.sh`) and runs `vnf.py on`. This writes the VNF's rules into the kernel (`iptables` or `tc`) and starts a small daemon that writes the log and serves the metrics for Prometheus. From then on the kernel handles the packets. Only the classifier sends packets to Python, and only the first one of each flow.

### Firewall: how a packet is blocked

The rules are in the `filter` table of `iptables`, chain `FORWARD` (packets that go through the VNF). They are checked from top to bottom and the first `ACCEPT` or `DROP` decides:

1. `ESTABLISHED,RELATED → ACCEPT`: the kernel remembers every accepted connection (conntrack), so the next packets of a connection and the replies of the servers pass here.
2. One `ACCEPT` rule per allowed service: source, destination, protocol and port (the `ALLOW` list in `vnfs/fw/vnf.py`).
3. Everything else → `DROP`.

The attacker (`10.0.1.66`) matches no allowed service, so its packets reach the last rule and are dropped. `NFLOG` rules copy the first packet of each allowed connection and the dropped packets (at most 20 per second) to the log, without deciding anything.

### Classifier: how a packet gets its DSCP

The rules are in the `mangle` table, the one used to change packets.

1. The first packet of a flow has no decision yet, so it goes through `NFQUEUE` to the Python daemon, where Scapy opens it and picks the class. In rules mode: ICMP, or RTP version 2 to a port between 16384 and 32767 → VoIP, any other UDP → video, TCP → bulk.
2. The daemon gives the packet a mark (1 VoIP, 2 video, 3 bulk) and sends it back through the rules.
3. The rule for that mark saves it in the connection (`CONNMARK`), writes the DSCP (46, 26 or 0) and accepts the packet.
4. The next packets of the flow get the mark back from the connection (`CONNMARK --restore-mark`) and are marked in the kernel. They never go to Python.

If the daemon is not running, `--queue-bypass` lets the packets through without a DSCP, so the classifier never cuts the traffic.

### Policer: how VoIP goes first

`tc` builds an HTB tree on `eth1`, where the packets leave the VNF. Filters on the DSCP send each packet to the queue of its class (VoIP or video), and everything else goes to bulk.

During the tests the clients send more than the link can carry (TCP bulk takes all it can get), so there is always a queue, and the interface can only send one packet at a time. HTB first gives every class its guaranteed rate, then lends what is left by priority, up to the ceiling. A VoIP packet (priority 0) is the next one to leave, so it waits for about one packet instead of hundreds of bulk packets.

The total is 19 Mbit/s, just below the 20 Mbit/s link. This way the queue forms in `vnf-pol`, where we choose the order, and not in the next router, which has a single queue.

### Monitor and dashboard

`vnf-mon` changes nothing. A raw socket gives it a copy of every packet that arrives, it reads the DSCP and counts packets and bytes per class, and every second it writes the rate of each class to its log and to a CSV file.

Every VNF serves its own numbers on port 9100. Prometheus reads them every second over CORE's control network, which is separate from the network being measured, and Grafana shows them.

## ML classification

Besides the rules (RTP to the RTP port range or ICMP → VoIP, other UDP → video, TCP → bulk), the classifier has an ML mode that also looks at how a flow behaves, not just its protocol. It watches the first 8 packets of each flow (or fewer if the flow is slow, after 1 s) and a scikit-learn decision tree picks the class from 13 features: protocol, packet sizes (mean, deviation, min, max, share of small and large packets), inter-arrival times (mean, deviation, max) and rate. IPs and ports are not used. While a flow is being watched its packets go as best effort; after that it gets its DSCP like in rules mode.

### Modes and retraining

The mode can be switched while traffic is running, without restarting the VNF (inside a VNF terminal, `clsmode ml` does the same):

```bash
docker exec vnf-cls python3 /app/vnf.py mode            # current mode
docker exec vnf-cls python3 /app/vnf.py mode ml         # decision tree
docker exec vnf-cls python3 /app/vnf.py mode rules      # protocol rules, decided on the first packet
docker exec vnf-cls python3 /app/vnf.py mode collect    # rules, and records every flow for training
```

Switching clears the VNF's connection tracking, so flows that are already running are classified again in the new mode.

In `collect` mode the VNF keeps classifying with the rules and records every flow with its features and true class. `train` retrains on synthetic plus recorded flows, and the VNF loads the new model by itself:

```bash
docker exec vnf-cls python3 /app/vnf.py mode collect
sudo python3 tests/traffic.py --duration 300
docker exec vnf-cls python3 /app/vnf.py train
docker exec vnf-cls python3 /app/vnf.py status          # model accuracy and live accuracy per mode
```

CORE recreates the container on every play, so the recorded flows have to be copied into the repository to be kept (`docker cp vnf-cls:/var/log/cls.flows.csv vnfs/cls/ml/data/lab_$(date +%F).csv`), and every image build then trains on them. With the 94 flows we recorded this way, the model got all 19 lab flows kept for testing right. Flows recorded in `ml` mode are ignored when training, because they come from the accuracy tests.

### Model

The image trains the model when it is built, on synthetic flows (RTP with several codecs, pings, iperf3, frame-based video, TCP uploads, QUIC-like bulk, control connections) plus any lab data in `vnfs/cls/ml/data/`. Each training run compares a decision tree with a random forest on a 25 % holdout and with 5-fold cross-validation:

| Model | Holdout accuracy | 5-fold CV | Time per flow |
| --- | ---: | ---: | ---: |
| Decision tree | 99.7 % | 99.8 % ± 0.3 | ~0.14 ms |
| Random forest | 99.9 % | 99.9 % ± 0.2 | ~10 ms |

We kept the tree: it's almost as accurate, much faster, and it can be printed as rules (`train.py` shows it). Most of this data is generated by us, so these numbers are probably better than they would be with real internet traffic.

### Results on lab traffic

`tests/cls_accuracy.py` runs the same random traffic (300 s, seed 42) in rules and in ML mode and checks every decision against the server each flow went to:

| Mode | Flows | Accuracy | VoIP F1 | Video F1 | Bulk F1 | VoIP RTT avg |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Rules | 88 | 100 % | 1.00 | 1.00 | 1.00 | 21.3–22.0 ms |
| ML | 87 | 100 % | 1.00 | 1.00 | 1.00 | 21.4–22.1 ms |

Both get everything right, but this is an easy test: in our lab each application uses a different protocol, and the model also sees the protocol. It shows that the ML mode works on live traffic, including the real RTP call, not that it's better than the rules. VoIP latency and loss (0 %) were the same in both modes. The data is in `results/accuracy/`.

### Code

| File (`vnfs/cls/ml/`) | What it does |
| --- | --- |
| `features.py` | per-flow window (8 packets or 1 s) and the 13 features |
| `synth.py` | synthetic flow generator, cut by the same rule the VNF uses to decide |
| `train.py` | trains and compares the models, prints the report, confusion matrix and tree, saves `model.joblib` and `model.meta.json` |
| `model.py` | loads the model and reloads it when the file changes |
| `data/` | lab flows recorded in `collect` mode, used when the image is built |

## Results

Measured with the current rates (video 13 Mbit/s and bulk 5 Mbit/s guaranteed) on an Ubuntu 22.04 VM. VoIP is a real RTP call (`tests/rtp.py`, 200-byte packets every 20 ms like G.711) for 35 s, with an 8 Mbit/s UDP video stream for 30 s and 4 TCP bulk transfers from t = 5 s, which saturates the 20 Mbit/s link. The same load goes through four setups: `bypass` (direct link, no VNFs), `off` (chain with the VNFs off), `nopol` (firewall and classifier on, policer off) and `on` (everything on). Values are mean ± standard deviation over 3 runs (`tests/run_tests.py --name final --runs 3`).

| Metric | bypass | off | nopol | on |
| --- | ---: | ---: | ---: | ---: |
| Attacker blocked | no | no | yes | yes |
| VoIP RTT avg (ms) | 279.6 ± 9.6 | 286.6 ± 2.9 | 281.6 ± 1.2 | **21.9 ± 0.1** |
| VoIP RTT p95 (ms) | 593.2 ± 1.6 | 592.5 ± 1.8 | 593.7 ± 1.7 | **23.1 ± 0.2** |
| VoIP jitter (ms) | 4.17 ± 0.36 | 4.28 ± 0.30 | 4.00 ± 0.23 | **0.61 ± 0.05** |
| VoIP loss (%) | 0.13 ± 0.09 | 0.17 ± 0.06 | 0.19 ± 0.09 | **0.00** |
| Video throughput (Mbit/s) | 8.00 | 8.00 | 8.00 | 8.00 |
| Video loss (%) | 0.17 ± 0.02 | 0.17 ± 0.01 | 0.17 ± 0.02 | **0.00** |
| Bulk throughput (Mbit/s) | 9.5 ± 1.6 | 9.1 ± 0.7 | 10.4 ± 0.2 | 9.3 ± 1.1 |
| VNF CPU (% of one core) | 0.4 | 5.9 ± 0.2 | 7.9 ± 0.5 | 10.8 ± 0.2 |
| VNF memory (MB) | 18 | 18 | 102 | 114 |

![VoIP latency under load](docs/readme/voip_latency.png)

As soon as the bulk transfers start (t = 5 s), VoIP waits behind them in one shared queue and its RTT climbs to ~600 ms, in every setup except `on`, where it stays at ~22 ms with no loss. `nopol` is as bad as no VNFs at all: the classifier marks VoIP as EF correctly, but nothing on the path acts on the marking. Classification only pays off together with the scheduler. Going through the chain with the VNFs off costs no measurable latency (`off` against `bypass`), and bulk throughput changes more between runs than between setups.

![Comparison](docs/readme/comparison.png)

![VNF CPU use](docs/readme/resources.png)

The monitor is the most expensive VNF (about 6 % of a core): it counts every packet in Python, while the firewall, classifier and policer do their per-packet work in the kernel (iptables, `tc`) and use 1–2 % each. It is on in every setup because it is the measuring point. `docker stats` only counts each container's own processes, not packet forwarding in the kernel. The extra memory with `nopol`/`on` is mostly the classifier's Python libraries (Scapy, scikit-learn).

### Load, loss and delay

Same load, changing one condition at a time, with the VNFs `off` and `on` (3 runs each, `tests/sweep.py`). Loss and delay are added with `netem` on every client and server, so a round trip goes through them twice.

| Video rate | VoIP RTT off | VoIP RTT on | Video loss off | Video loss on | Bulk off | Bulk on |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 Mbit/s | 256 ms | 21.6 ms | 0.15 % | 0 % | 11.8 Mbit/s | 13.7 Mbit/s |
| 8 Mbit/s | 279 ms | 21.8 ms | 0.18 % | 0 % | 9.3 Mbit/s | 9.9 Mbit/s |
| 12 Mbit/s | 304 ms | 22.0 ms | 0.21 % | 0 % | 6.4 Mbit/s | 6.1 Mbit/s |
| 16 Mbit/s | 365 ms | 21.9 ms | 0.28 % | 9.9 % | 3.2 Mbit/s | 4.1 Mbit/s |

![Latency against load](results/load/sweep_video.png)

Without the VNFs VoIP gets worse as the load grows; with them it stays at ~22 ms. Video has no loss as long as it fits in its 13 Mbit/s; at 16 Mbit/s it asks for more than its share and takes the loss itself, while bulk keeps its guaranteed part.

| Network loss | VoIP RTT off | VoIP RTT on | VoIP loss off / on | Video loss off / on |
| --- | ---: | ---: | ---: | ---: |
| 0 % | 286 ms | 21.8 ms | 0.27 / 0 % | 0.16 / 0 % |
| 1 % | 40 ms | 21.6 ms | 1.9 / 1.9 % | 0.9 / 1.0 % |
| 3 % | 24 ms | 21.7 ms | 5.9 / 6.3 % | 3.0 / 3.1 % |

![Network loss](results/loss/sweep_loss.png)

The VNFs can't prevent loss that happens outside the chain: VoIP loses about twice the network loss (request and reply) with or without them. Without the VNFs the latency drops with loss only because TCP backs off and the shared queue no longer fills; with them VoIP stays at ~22 ms and its jitter at ~0.6 ms.

| Extra delay (each end) | VoIP RTT off | VoIP RTT on | VoIP jitter off / on |
| --- | ---: | ---: | ---: |
| 0 ms | 265 ms | 21.8 ms | 4.4 / 0.6 ms |
| 20 ms | 294 ms | 62.2 ms | 5.1 / 0.7 ms |
| 40 ms | 329 ms | 102.1 ms | 5.9 / 0.7 ms |

![Network delay](results/delay/sweep_delay.png)

With the VNFs on, VoIP latency grows by exactly the delay added (twice per round trip) but has no queueing on top of it, so even with 40 ms at each end it stays under the 150 ms recommended for voice (ITU-T G.114). Without them the queue adds about 240 ms in every case.

### Tuning

| Bulk ceiling | VoIP RTT | VoIP jitter | Video loss | Bulk |
| --- | ---: | ---: | ---: | ---: |
| 10 Mbit/s | 21.6 ms | 0.54 ms | 0 % | 9.4 Mbit/s |
| 14 Mbit/s | 22.0 ms | 0.64 ms | 0 % | 9.9 Mbit/s |
| 19 Mbit/s | 21.9 ms | 0.63 ms | 0 % | 9.9 Mbit/s |

![Bulk ceiling](results/tuning/sweep_bulk_ceil.png)

Lowering the bulk ceiling doesn't help VoIP, which the priorities already protect, and at 10 Mbit/s it only takes throughput away from bulk. So the ceiling stays at 19 Mbit/s, and bulk can use whatever the other classes leave free.

## How to run

Needs a fresh Ubuntu 22.04 or newer (VM, or WSL 2 with systemd). One script installs and sets up everything: CORE 9.2.1, Docker and Compose, iperf3, tcpdump, the kernel modules, the VNF images, and Prometheus and Grafana.

```bash
sudo bash setup.sh             # once; safe to re-run

# later, after changing a VNF's code:
sudo docker compose build cls  # rebuild one VNF image (or no name for all)
sudo docker compose up -d      # (re)start Prometheus and Grafana
```

Open `topology/chain.xml` in `core-gui` and press play. That's it: traffic already goes through the VNF chain (a session hook in `chain.xml` also allows forwarding on the host).

If a session didn't shut down cleanly, the next play can fail with "container name already in use" or "File exists". Clean up and press play again:

```bash
sudo docker rm -f vnf-fw vnf-cls vnf-pol vnf-mon
for i in $(ip -o link | grep -o 'beth[0-9.]*' | sort -u); do sudo ip link del $i; done
```

If the VNF tests see no traffic at all (all firewall counters at 0), r1 may have started without its route to the chain (seen after rebooting the VM). Set it again with `sudo python3 orchestrator/qosi.py chain`.

To compare with the direct link, switch the path (the test scripts do this by themselves):

```bash
sudo python3 orchestrator/qosi.py bypass    # direct link r1 <-> r2
sudo python3 orchestrator/qosi.py chain     # back through the VNFs
```

Each VNF is controlled the same way:

```bash
docker exec vnf-fw  python3 /app/vnf.py on | off | status | logs
docker exec vnf-cls python3 /app/vnf.py on [rules|ml|collect] | off | status | mode [rules|ml|collect] | train | logs
docker exec vnf-pol python3 /app/vnf.py on | off | status | logs
docker exec vnf-mon python3 /app/vnf.py on | off | status | metrics | logs
```

Grafana is at <http://localhost:3000>. Every VNF exports its own metrics to Prometheus (`:9100`, over CORE's control network), and the dashboard has one section for each VNF, in the order of the chain, followed by the VoIP quality (latency, jitter and loss) and the video quality (loss and jitter). The quality sections only have data while a test is running.

### Tests and experiments

```bash
sudo bash vnfs/fw/test.sh      # isolated test of each VNF
sudo bash vnfs/cls/test.sh     # rules + ml (or just: rules | ml)
sudo bash vnfs/pol/test.sh
sudo bash vnfs/mon/test.sh

sudo python3 tests/run_tests.py --name final --runs 3        # bypass / off / nopol / on

sudo python3 tests/sweep.py --name load    --scenarios off on --runs 3 --video 4M 8M 12M 16M   # latency vs load
sudo python3 tests/sweep.py --name loss    --scenarios off on --runs 3 --loss 0% 1% 3%
sudo python3 tests/sweep.py --name delay   --scenarios off on --runs 3 --delay 0ms 20ms 40ms
sudo python3 tests/sweep.py --name tuning  --scenarios on --runs 3 --bulk-ceil 10mbit 14mbit 19mbit

sudo python3 tests/traffic.py --duration 300 --seed 42 --atk  # random traffic
sudo python3 tests/cls_accuracy.py --name accuracy --duration 300 --seed 42   # rules vs ML accuracy
```

The scenarios run the same load through different setups: `bypass` (direct link, no VNFs), `off` (chain with the VNFs off, i.e. the cost of the extra hops), `nopol` (firewall and classifier on, policer off) and `on` (everything on). VoIP is a real RTP stream like a G.711 call (200-byte packets every 20 ms to UDP port 20000, sent back by `srv-voip` to measure the round trip time; see `tests/rtp.py`), video as an 8 Mbit/s HD stream and bulk as 4 TCP transfers. Results are saved in `results/<name>/`. Git only keeps the final ones: `final`, `accuracy`, `load`, `loss`, `delay` and `tuning`.

## Repository

```text
setup.sh                 machine setup
docker-compose.yml       VNF image builds, Prometheus and Grafana
topology/chain.xml       CORE topology
orchestrator/qosi.py     switch path: chain | bypass
vnfs/base/               shared base image
vnfs/fw|cls|pol|mon/     each VNF: vnf.py, test.sh, Dockerfile
vnfs/cls/ml/             ML classifier (see ML classification above) and lab training data
results/                 data of the final tests
tests/                   scenario runner, parameter sweeps, random traffic, classifier accuracy
docs/                    final report (QoSI-TP3-G9-Rel.tex and .pdf)
docs/figures/            images of the final report
docs/assignment/         assignment brief
docs/progress/           progress report and its screenshots
docs/readme/             diagram and graphs shown in this README
```

## Authors

| Name | Number |
| --- | --- |
| Luís Lopes | PG64182 |
| Paulo Brochado | PG64183 |
| Vítor Mina | PG64044 |
