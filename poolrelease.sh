#!/bin/bash
# poolrelease.sh -- PHYSICAL flavour only: run by topstor-poolrelease.service (poolreleaseunit.sh) while the node shuts down.
#
# QSD5.344: every leg of a pool, the node's own disks too, is an iSCSI disk.  At a shutdown iscsi-shutdown.service logs out of all
# targets, while systemd takes the pools' mounts for local ones and unmounts them later, in no relation to iSCSI.  With writes still
# to be stored the pool had lost all its legs: 'umount' hung, systemd waited 2 x 270 s for it and 3 min more at the end, and because the
# node still answered, the other node took over only after 13 min.  So the pools are handed over first, while their disks still
# answer, as cstop.sh does in the container flavour.  A node without an imported pool (a member) is done at once.
#
# Never -f, never a SUSPENDED pool, never while a loop of this node that could import the pool again still runs (the other node may
# import it as soon as it is exported).  Every command has a limit, all of them together $LIMIT seconds: a command that hangs is left
# behind and the shutdown goes on as it did before.
KS=${KS:-/proc/spl/kstat/zfs}; LOG=${LOG:-/root/poolrelease.log}; LIMIT=${LIMIT:-80}; ZPOOL=${ZPOOL:-/sbin/zpool}; TMP=${TMP:-/run}
LOOPS=${LOOPS:-'looper\.sh|/zfsping\.py|/zpooltoimport\.py|/selectspare\.py|/selectimport\.py|/docker_setup\.sh|/heartbeat\.py'}
SECONDS=0
log() { echo "`date '+%F %H:%M:%S'` poolrelease: $*" >> $LOG; }
# bounded <s> <command>: its rc, or 124 when it does not end in time (it is not waited for: a hanging zpool cannot be killed)
bounded() {
	local s=$1 f=$TMP/poolrelease.$$.$RANDOM n=0; shift
	[ $s -gt $((LIMIT-SECONDS)) ] && s=$((LIMIT-SECONDS))
	[ $s -le 0 ] && return 124
	( "$@" > $f.out 2>&1 < /dev/null; echo $? > $f.tmp; mv $f.tmp $f.rc ) > /dev/null 2>&1 &
	while [ $n -lt $((s*5)) ]; do
		[ -f $f.rc ] && { OUT=`cat $f.out`; n=`cat $f.rc`; rm -f $f.rc $f.out; return $n; }
		sleep 0.2; n=$((n+1))
	done
	OUT=; return 124
}
state() { cat $KS/$1/state 2>/dev/null; }
# every leg that ZFS calls ONLINE must answer a read; a leg that is known to be away does not matter
legsanswer() {
	local d
	bounded 10 $ZPOOL status -P $1 || return 1
	local legs=`echo "$OUT" | awk '$1 ~ /^\/dev\// && $2 == "ONLINE" {print $1}'`
	[ -n "$legs" ] || return 1
	for d in $legs; do bounded 6 dd if=$d of=/dev/null bs=4k count=1 iflag=direct || { BAD=$d; return 1; }; done
}

[ -f /TopStor/flavor.sh ] && . /TopStor/flavor.sh
is_container 2>/dev/null && exit 0
[ "$1" = stop ] || { echo "usage: poolrelease.sh stop (only while the node shuts down)"; exit 2; }
[ -n "$TESTRUN" ] || [ "`systemctl is-system-running 2>/dev/null`" = stopping ] || { log "the node is not shutting down: nothing done"; exit 0; }
pools=`ls $KS 2>/dev/null | grep '^pdhcp'`
[ -z "$pools" ] && { log "no pool is imported here"; exit 0; }
log "shutdown, pools here: "$pools
for i in 1 2 3 4 5 6 7 8 9 10; do loops=`pgrep -f "$LOOPS"`; [ -z "$loops" ] && break; sleep 1; done
[ -n "$loops" ] && { log "loops of this node still run ("$loops"): nothing exported"; exit 0; }
left=0
for p in $pools; do
	done=0
	for try in 1 2 3; do
		[ $SECONDS -ge $LIMIT ] && { log "$p: the $LIMIT s are over"; break; }
		case "`state $p`" in ONLINE|DEGRADED) ;; '') done=1; break ;; *) log "$p is `state $p`: not touched"; break ;; esac
		if ! legsanswer $p; then log "$p, try $try: not all of its disks answer ($BAD)"; sleep 5; continue; fi
		# what keeps a pool busy: the share containers on it, and LIO backstores on its zvols (iSCSI volumes)
		names=
		bounded 10 sh -c "docker ps -q | xargs -r docker inspect -f '{{.Name}} {{range .Mounts}}{{.Source}} {{end}}'"
		names=`echo "$OUT" | grep -E " /$p(/| |\$)" | awk '{print substr($1,2)}'`
		[ -n "$names" ] && { log "$p, try $try: stopping the share containers "$names; bounded 25 docker stop -t 5 $names; }
		[ -d /dev/zvol/$p ] && bounded 30 /pace/ciscsirelease.sh
		bounded 40 $ZPOOL export $p; rc=$?
		[ $rc -eq 0 ] && { done=1; log "$p exported"; break; }
		log "$p, try $try: export rc $rc $OUT"
		[ $rc -eq 124 ] && break
		sleep 2
	done
	[ $done = 1 ] || { left=1; log "$p stays imported"; }
done
log "done after $SECONDS s"
exit 0
