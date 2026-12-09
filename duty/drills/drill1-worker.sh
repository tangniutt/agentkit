#!/bin/sh
# Drill 1 dummy worker: first run sleeps (gets killed); second run finishes.
W=${DUTY_WORK_DIR:-$HOME/agentkit-work}
echo run >> "$W/drill1-counter"
n=$(wc -l < "$W/drill1-counter")
echo "drill1 run $n"
if [ "$n" -ge 2 ]; then echo "second run finished"; exit 0; fi
sleep 300
