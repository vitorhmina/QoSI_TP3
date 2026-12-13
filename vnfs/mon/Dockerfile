# The image of the mon VNF: the base image plus its own files.
FROM qosi-base
# copy the VNF code, the start script and the terminal settings into /app
COPY vnf.py entrypoint.sh bashrc.sh /app/
# remove Windows line endings, make the start script runnable, and add bashrc.sh to the
# terminal settings (so opening a terminal on the node in CORE shows the live log)
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/bashrc.sh \
    && chmod +x /app/entrypoint.sh \
    && cat /app/bashrc.sh >> /root/.bashrc
# what runs when CORE starts the container
ENTRYPOINT ["/app/entrypoint.sh"]
