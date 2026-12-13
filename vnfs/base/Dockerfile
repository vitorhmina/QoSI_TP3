# The base image: what every VNF needs. The 4 VNF images start FROM this one,
# so these packages are installed once and shared.
# Built by "docker compose build" (or setup.sh); CORE then runs the VNF images.
FROM ubuntu:22.04
# iproute2 (ip, tc), iptables, tcpdump (fw logs), ping, Python and the Prometheus library;
# the apt lists are deleted at the end to make the image smaller
RUN apt-get update && apt-get install -y --no-install-recommends \
    iproute2 iptables tcpdump iputils-ping python3 python3-pip python3-prometheus-client \
    && rm -rf /var/lib/apt/lists/*
# the script that adds the routes of each VNF (see chain-routes.sh)
COPY chain-routes.sh /usr/local/bin/chain-routes
# sed removes Windows line endings (\r) in case the file was edited on Windows; chmod +x makes it runnable
RUN sed -i 's/\r$//' /usr/local/bin/chain-routes && chmod +x /usr/local/bin/chain-routes
