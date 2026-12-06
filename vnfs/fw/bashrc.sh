# Added to the terminal settings of the firewall container.
# Opening a terminal on the node in CORE shows the live log; the 'logs' command shows it again.
alias logs='tail -n 30 -F /var/log/fw.log'
# only in a real terminal, and only once (not again in a shell started from this one)
if [ -t 1 ] && [ -z "$FW_LOG_SHOWN" ]; then
    export FW_LOG_SHOWN=1
    echo "=== vnf-fw live log (Ctrl+C for a shell, type 'logs' to resume) ==="
    tail -n 30 -F /var/log/fw.log
fi
