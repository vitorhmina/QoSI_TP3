# The image of the classifier: the base image plus Scapy, NetfilterQueue, conntrack and
# scikit-learn. The ML model is trained here, while the image is built.
FROM qosi-base
# NetfilterQueue is compiled by pip, so it needs build tools and libnetfilter-queue for a moment;
# the build tools are removed afterwards to make the image smaller
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3-scapy python3-dev build-essential conntrack \
        libnetfilter-queue-dev libnfnetlink-dev \
    && pip3 install --no-cache-dir NetfilterQueue scikit-learn \
    && apt-get purge -y build-essential python3-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*
# copy the VNF code, the start script, the terminal settings and the ML code and data
COPY vnf.py entrypoint.sh bashrc.sh /app/
COPY ml/ /app/ml/
# same as the other VNFs, then train the model (ml/model.joblib stays inside the image,
# so every classifier container starts with it)
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/bashrc.sh \
    && chmod +x /app/entrypoint.sh \
    && cat /app/bashrc.sh >> /root/.bashrc \
    && python3 /app/ml/train.py --quiet
# what runs when CORE starts the container
ENTRYPOINT ["/app/entrypoint.sh"]
