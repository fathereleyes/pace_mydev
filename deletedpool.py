#!/usr/bin/python3
# QSD5.339 (QC test 676 step 2): the record of a pool that was destroyed on purpose ("tombstone").
#
#   deletedpool/<pool> = <pool guid at the destroy, or '-'> <epoch>       (leader etcd, written by /TopStor/DGdestroyPool)
#
# DGdestroyPool writes it BEFORE the destroy and removes it again only when the destroy failed.  While a destroy runs, the
# loops still see the pool (imported, in the registry hosts/<host>/current), and they used to write its keys back right after
# DGdestroyPool had deleted them (ActPool by refreshactpool, poolnxt by the leader loop); the import loop then tried to import
# the destroyed pool every 9 s for ever and pools/<pool> appeared and vanished with every try.  Every writer of those keys
# asks tombstoned() first.
#
# A pool name can in principle be given again to a new pool (names are random, pdhcp<digits>).  The new pool has its own guid and
# its own ActPool/<pool>, so the record only counts while ActPool/<pool> is absent or still holds the destroyed guid, or when the
# guid that is asked about is the destroyed one.

from etcdgetpy import etcdget as get


def tombguid(leaderip, pool):
 # the guid of the record ('' when there is none, '-' when the destroy did not know it)
 try:
  val = str(get(leaderip, 'deletedpool/'+str(pool))[0])
 except Exception:
  return ''
 if val in ('_1', '') or 'not reachable' in val:
  return ''
 return (val.split() or ['-'])[0]


def tombstoned(leaderip, pool, guid=''):
 # True: <pool> (with <guid>, when given) is a pool that was destroyed on purpose and must not be imported, adopted, assigned a
 # next host, or get its ActPool back
 tg = tombguid(leaderip, pool)
 if tg == '':
  return False
 guid = str(guid or '')
 if guid.isdigit() and tg.isdigit() and guid == tg:
  return True
 try:
  act = str(get(leaderip, 'ActPool/'+str(pool))[0])
 except Exception:
  act = '_1'
 if tg.isdigit() and act.isdigit() and act != tg:
  return False             # the name belongs to a newer pool (its own ActPool id)
 return True


if __name__ == '__main__':
 import sys
 # dry run: deletedpool.py <leaderip> <pool> [guid]
 print(tombguid(sys.argv[1], sys.argv[2]) or '-', tombstoned(*sys.argv[1:4]))
