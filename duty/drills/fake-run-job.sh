#!/bin/sh
# Drill-only stand-in for ~/agentkit-work/run-job.sh (no worker-model quota).
# Same artefact contract: <job>.pid, <job>.log, <job>.done (only on normal exit).
JOB=$1; BRIEF=$2
W=${DUTY_WORK_DIR:-$HOME/agentkit-work}
rm -f "$W/$JOB.done"
setsid sh "$BRIEF" > "$W/$JOB.log" 2>&1 &
CHILD=$!
echo $CHILD > "$W/$JOB.pid"
trap 'kill -TERM -$CHILD 2>/dev/null; exit 143' TERM INT HUP
wait $CHILD
RC=$?
trap - TERM INT HUP
if [ "$RC" -lt 128 ]; then
  echo "exit=$RC at $(date -Is)" > "$W/$JOB.done"
fi
