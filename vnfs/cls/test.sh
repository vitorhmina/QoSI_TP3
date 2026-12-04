#!/bin/bash
# Usage: sudo bash vnfs/cls/test.sh [all|rules|ml]
WHAT=${1:-all}
case $WHAT in all|rules|ml) ;; *) echo "Usage: sudo bash vnfs/cls/test.sh [all|rules|ml]"; exit 1;; esac

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }
S=$(ls -td /tmp/pycore.* 2>/dev/null | head -1)
[ -n "$S" ] || { echo "No CORE session: open topology/chain.xml and press play"; exit 1; }
r() { vcmd -c $S/$1 -- "${@:2}"; }
RTP="$(cd "$(dirname "$0")/../.." && pwd)/tests/rtp.py"
docker exec vnf-cls true 2>/dev/null \
    || { echo "vnf-cls is not running: press play in CORE"; exit 1; }
r r1 ip route get 10.0.20.10 2>/dev/null | grep -q "via 10.0.100.2" \
    || { echo "Traffic is not going through the VNF chain (bypass active or routes missing):"\
" sudo python3 orchestrator/qosi.py chain"; exit 1; }

CAP=/tmp/cls_cap.txt
TOS=()

# capture <packets> <tcpdump filter> <command>, saves the tos of each packet in TOS
capture() {
    local n=$1 filt=$2; shift 2
    docker exec vnf-cls timeout 8 tcpdump -ni eth1 -v -c "$n" "$filt" > $CAP 2>&1 &
    local pid=$!
    sleep 1
    "$@" > /dev/null 2>&1 || echo "     (traffic command failed: $*)"
    wait $pid
    TOS=($(grep -o 'tos 0x[0-9a-f]*' $CAP | cut -d' ' -f2))
}

# check <description> <expected tos> <tos>
check() {
    [ "$3" = "$2" ] && echo "OK   $1 (tos $3)" || echo "FAIL $1 (expected $2, got ${3:-nothing})"
}
ok()   { echo "OK   $*"; }
fail() { echo "FAIL $*"; }

docker exec vnf-cls python3 /app/vnf.py on rules > /dev/null
r srv-video iperf3 -s -D -p 5301
r srv-bulk  iperf3 -s -D -p 5301
r srv-voip  python3 "$RTP" server &
sleep 3  # the classifier daemon needs a moment to load Scapy, before that packets pass unmarked

if [ "$WHAT" != ml ]; then
    echo "--- rules"
    capture 1 "icmp and src 10.0.1.10" r c-voip ping -c 3 -W 1 10.0.20.10
    check "voip  ICMP  -> EF" 0xb8 "${TOS[0]}"
    capture 1 "icmp and src 10.0.1.10" r c-voip ping -c 3 -W 1 -Q 0x20 10.0.20.10
    check "voip  client-set CS1 is overwritten -> EF" 0xb8 "${TOS[0]}"
    capture 1 "udp and dst port 20000" r c-voip python3 "$RTP" client 10.0.20.10 -c 3
    check "voip  RTP call -> EF" 0xb8 "${TOS[0]}"
    capture 1 "udp and dst port 5301" r c-video iperf3 -c 10.0.20.20 -p 5301 -u -b 1M -t 2
    check "video UDP   -> AF31" 0x68 "${TOS[0]}"
    capture 1 "tcp and dst port 5301 and src 10.0.1.30" r c-bulk iperf3 -c 10.0.20.30 -p 5301 -t 2
    check "bulk  TCP   -> BE" 0x0 "${TOS[0]}"
fi

if [ "$WHAT" != rules ]; then
    echo "--- ml"
    if ! docker exec vnf-cls test -f /app/ml/model.joblib; then
        echo "SKIP ml checks: no model in the image (sudo docker compose build cls, remove the old"\
" vnf-* containers and press play again)"
    else
        ok "model present in the image"
        before=$(docker exec vnf-cls pgrep -f "vnf.py daemon")
        docker exec vnf-cls python3 /app/vnf.py mode ml > /dev/null
        sleep 1
        after=$(docker exec vnf-cls pgrep -f "vnf.py daemon")
        [ "$(docker exec vnf-cls python3 /app/vnf.py mode)" = "ml" ] && ok "mode is ml" || fail "mode is not ml"
        [ -n "$before" ] && [ "$before" = "$after" ] && ok "switched live (daemon pid $after kept)" \
            || fail "daemon restarted or not running (pid before '$before', after '$after')"

        # the model decides after 8 packets, so the first and the 12th should be different
        capture 12 "icmp and src 10.0.1.10" r c-voip ping -c 15 -i 0.05 -W 1 10.0.20.10
        check "voip  ICMP  first packet, observed -> BE" 0x0 "${TOS[0]}"
        check "voip  ICMP  after the window       -> EF" 0xb8 "${TOS[-1]}"
        capture 12 "udp and dst port 20000" r c-voip python3 "$RTP" client 10.0.20.10 -c 15
        check "voip  RTP   first packet, observed -> BE" 0x0 "${TOS[0]}"
        check "voip  RTP   after the window       -> EF" 0xb8 "${TOS[-1]}"
        capture 12 "udp and dst port 5301" r c-video iperf3 -c 10.0.20.20 -p 5301 -u -b 2M -t 3
        check "video UDP   first packet, observed -> BE" 0x0 "${TOS[0]}"
        check "video UDP   after the window       -> AF31" 0x68 "${TOS[-1]}"
        capture 12 "tcp and dst port 5301 and src 10.0.1.30" r c-bulk iperf3 -c 10.0.20.30 -p 5301 -t 3
        check "bulk  TCP   after the window       -> BE" 0x0 "${TOS[-1]}"
        echo; docker exec vnf-cls tail -n 6 /var/log/cls.log
    fi
fi

r srv-video pkill iperf3
r srv-bulk  pkill iperf3
r srv-voip  pkill -f "rtp.py server"
echo; docker exec vnf-cls python3 /app/vnf.py status
docker exec vnf-cls python3 /app/vnf.py mode rules > /dev/null
