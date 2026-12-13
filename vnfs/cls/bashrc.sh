# Added to the terminal settings of the classifier container.
# Opening a terminal on the node in CORE shows the live log; the 'logs' command shows it again.
alias logs='tail -n 30 -F /var/log/cls.log'
alias clsmode='python3 /app/vnf.py mode'
# only in a real terminal, and only once (not again in a shell started from this one)
if [ -t 1 ] && [ -z "$CLS_LOG_SHOWN" ]; then
    export CLS_LOG_SHOWN=1
    echo "=== vnf-cls live log (Ctrl+C for a shell, type 'logs' to resume) ==="
    tail -n 30 -F /var/log/cls.log
fi
