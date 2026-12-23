#!/bin/sh
# poolreleaseunit.sh -- PHYSICAL flavour only (docker_setup.sh, at every start): the unit that runs poolrelease.sh at a shutdown.
# It lives in /run, so it is made anew with the code of each start.  systemd stops units in the reverse order of their start order:
# After= the disks' and the containers' services = the pools are released before any of them stops; Before=rc-local.service = after
# the loops (they belong to rc-local.service) have ended.  Starting it does nothing.
[ -f /TopStor/flavor.sh ] && . /TopStor/flavor.sh
is_container 2>/dev/null && exit 0
u=${UNITDIR:-/run/systemd/system}/topstor-poolrelease.service
mkdir -p `dirname $u`
cat > $u.new <<'U'
[Unit]
Description=TopStor: release the pools before the disks go
After=local-fs.target network-online.target NetworkManager.service firewalld.service docker.service docker.socket containerd.service
After=iscsid.service iscsid.socket iscsi.service iscsi-shutdown.service target.service
Before=rc-local.service
RefuseManualStop=yes

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/true
ExecStop=-/bin/bash /pace/poolrelease.sh stop
TimeoutStopSec=100
KillMode=process
SendSIGKILL=no
U
cmp -s $u.new $u && rm -f $u.new || { mv $u.new $u; [ -n "$UNITDIR" ] || systemctl daemon-reload; }
[ -n "$UNITDIR" ] || systemctl start --no-block topstor-poolrelease.service
exit 0
