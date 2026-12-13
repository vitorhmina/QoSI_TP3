# Added to the terminal settings of the monitor container.
# Opening a terminal on the node in CORE shows the live log; the 'logs' command shows it again.
alias logs='tail -n 30 -F /var/log/mon.log'
# only in a real terminal, and only once (not again in a shell started from this one)
if [ -t 1 ] && [ -z "$MON_LOG_SHOWN" ]; then
    export MON_LOG_SHOWN=1
    echo "=== vnf-mon live log (Ctrl+C for a shell, type 'logs' to resume) ==="
    tail -n 30 -F /var/log/mon.log
fi
