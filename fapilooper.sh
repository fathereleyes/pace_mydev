#!/usr/bin/sh
# The login API (fapi.py inside the flask container). Started on EVERY node by docker_setup.sh (and again, guarded, by
# docker_primary.sh on a take-over): a member has no flask container until it takes the cluster over, so the loop waits
# quietly until the container runs.  One looper per node: a second start leaves at once (flock on /var/run/fapilooper.lock).
exec 9>/var/run/fapilooper.lock
if command -v flock >/dev/null 2>&1; then
 flock -n 9 || exit 0
fi
fapipy() {
cd /TopStor
 docker exec flask /TopStor/fapi.py >> /TopStordata/flask_stdout.log 2>&1 9>&-
}

while true;
do
 # no flask container on this node (a member): nothing to start, no log line
 if [ "`docker inspect -f '{{.State.Running}}' flask 2>/dev/null 9>&-`" = "true" ]; then
  fapipy
 fi
 # 2 s, not 10: on a node that takes the cluster over the flask container appears at some moment, and the
 # API must be started right away (10 s here was up to 10 s of the fail over time)
 sleep 2 9>&-
done
