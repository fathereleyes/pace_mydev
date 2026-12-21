#!/usr/bin/python3
import subprocess, sys
import os
from logqueue import queuethis, initqueue
from etcdput import etcdput as put
from etcdgetpy import etcdget as get 
from etcddel import etcddel as dels
from poolstoimport import getpoolstoimport, initgetpoolstoimport
from allphysicalinfo import getall 
from zfslabels import ScanGate
from deletedpool import tombstoned
from time import time as stamp
from time import sleep
from ast import literal_eval as mtuple


#leader=get('leader','--prefix')[0][0].split('/')[1]
stampi = str(stamp())

def selecthosting(minhost,hostname,hostpools):
 if len(hostpools) < minhost[1]:
  minhost = (hostname, len(hostpools))
 return minhost


def dosync(sync, *args):
  global leader, leaderip, myhost, myhostip, etcdip, stmapi
  #dels(leaderip, sync)  
  put(leaderip, *args)
  put(leaderip, args[0]+'/'+leader,args[1])
  return 

def selecthost(poolinfo,readies):
    global leader, leaderip, myhost, myhostip, etcdip, stmapi
    mincount = 1000000000 
    selectedhost = 'nohost'
    for hostinfo in readies:
        host = hostinfo[0].split('/')[1]
        if myhost == host and len(readies) > 1  :
            continue   ########  pass this since we are searching for the next host 
        counts = list(str(poolinfo['raids'])).count(host)
        if counts  < mincount:
            selectedhost =  host
            mincount = counts
        #elif selectedhost[0] == counts:
        #    selectedhost[1] = selectedhost[1] + [ host ]
    return selectedhost
        
def foreignpool(pool):
 # container flavour: one kernel for every cluster, so a pool of ANOTHER cluster is visible here.  Its owner (zfs property
 # topstor:owner, /pace/cpoolowner.sh) is a host this cluster has never known (no ipaddr/<host> key): never import,
 # reguid or re-own such a pool, and drop what already points at it (seen in QC test 23, QSD5.280).
 if not (os.path.exists('/.dockerenv') or os.path.isdir('/sys/class/net/eth10')):
  return False
 try:
  owner = subprocess.run(['/pace/cpoolowner.sh','of',pool],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL).stdout.decode().strip()
 except Exception:
  return False
 if owner in ('', '-', myhost):
  return False
 return str(get(leaderip,'ipaddr/'+owner)[0]) == '_1'

def poolonline(pool):
 # "zpool reguid / export / import ..." wait for a transaction group.  On a SUSPENDED pool (its disks are gone) that
 # wait never ends, in the kernel (state D, not killable), and it holds ZFS's global lock: after that every zpool /
 # zfs command on the host hangs until the host is rebooted (seen on 2026-10-07, twice).  So such a pool is left
 # alone here; /pace/closthost.sh (container flavour) gives it its disks back and resumes it first.
 try:
  with open('/proc/spl/kstat/zfs/'+pool+'/state') as f:
   return f.read().strip() in ('ONLINE', 'DEGRADED')   # DEGRADED answers; only SUSPENDED hangs
 except OSError:
  return False


def poolishere(pool):
 # container flavour: one kernel, the owner is written on the pool; physical: the pool is imported here or it is not
 if os.path.exists('/.dockerenv') or os.path.isdir('/sys/class/net/eth10'):
  try:
   res = subprocess.run(['/pace/cpoolowner.sh','of',pool],stdout=subprocess.PIPE,timeout=30)
   return res.stdout.decode('utf-8','replace').strip() in (myhost, '')
  except Exception:
   return True       # unknown: keep the marker
 return os.path.exists('/proc/spl/kstat/zfs/'+pool)


def importlog(pool, text, once=False):
 # /root/zpooltoimport.log; once=True: the same text for the same pool is written only once (the import is retried every 9 s)
 state = '/root/zpooltoimport.state'
 try:
  if once:
   try:
    with open(state) as f:
     seen = f.read().split('\n')
   except OSError:
    seen = []
   if pool+' '+text in seen:
    return
   with open(state,'a') as f:
    f.write(pool+' '+text+'\n')
  with open('/root/zpooltoimport.log','a') as f:
   f.write(str(stamp())+' '+pool+' '+text+'\n')
 except Exception:
  pass


def scanids(pool, poolid=None):
 # ids (and states) of the pools named <pool> (or with the id <poolid>) that 'zpool import' lists here; None when the scan
 # itself did not run or failed (then nothing is known)
 try:
  res = subprocess.run(['timeout','90','/sbin/zpool','import'],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 except Exception:
  return None
 out = res.stdout.decode('utf-8','replace')
 err = res.stderr.decode('utf-8','replace')
 # rc 1 with "no pools available to import" is a normal, empty answer; anything else without output is not an answer
 if res.returncode != 0 and out.strip() == '' and 'no pools available' not in err:
  return None
 ids, name, pid = [], '', ''
 for line in out.split('\n'):
  w = line.split()
  if len(w) >= 2 and w[0] == 'pool:':
   name = w[1]
  elif len(w) >= 2 and w[0] == 'id:':
   pid = w[1]
  elif len(w) >= 2 and w[0] == 'state:' and (name == pool or (poolid and pid == poolid)):
   ids.append(pid+'('+w[1]+')')
 return ids


GIVEUP_SECONDS = 300          # a pool that no disk of a complete, ready cluster carries is given up after this long
GIVEUP_STATE = '/root/zpooltoimport.giveup'

def giveupclock(pool, cond):
 # seconds for which <cond> has been true for <pool> without a break (kept in GIVEUP_STATE, the import runs every 9 s as a new
 # process); cond False clears the pool's clock
 now = stamp()
 clocks = {}
 try:
  with open(GIVEUP_STATE) as f:
   for line in f:
    w = line.split()
    if len(w) == 2:
     clocks[w[0]] = float(w[1])
 except (OSError, ValueError):
  clocks = {}
 changed = False
 if cond and pool not in clocks:
  clocks[pool] = now
  changed = True
 elif not cond and pool in clocks:
  del clocks[pool]
  changed = True
 if changed:
  try:
   with open(GIVEUP_STATE,'w') as f:
    f.write(''.join(p+' '+str(t)+'\n' for p, t in clocks.items()))
  except OSError:
   pass
 return (now - clocks[pool]) if cond else 0


def clusterready():
 # True when every node this cluster knows (ipaddr/<host>, ActivePartners/<host>) is ready: then every disk of the cluster is
 # visible from here.  A node that is down or still coming back = False (its disks may hold the pool: a take over must wait)
 try:
  names = set()
  for prefix in ('ipaddr', 'ActivePartners'):
   for k in get(leaderip, prefix, '--prefix'):
    if isinstance(k, (list, tuple)) and '/' in str(k[0]):
     names.add(str(k[0]).split('/')[1])
  ready = set(str(k[0]).split('/')[1] for k in get(leaderip, 'ready', '--prefix') if isinstance(k, (list, tuple)) and '/' in str(k[0]))
 except Exception:
  return False
 return len(names) > 0 and names <= ready


def giveup(pool, why):
 # the import of <pool> stops for good: its assignment (poolnxt), its id (ActPool) and its pools/ marker go, on the leader and,
 # through the sync requests, on every node (the forms checksyncs.py applies: Del_<prefix>_<pool>)
 importlog(pool, 'import given up: '+why)
 stampit = str(stamp())
 dels(leaderip, 'poolnxt', pool)
 dels(leaderip, 'sync/poolnxt', pool)
 dosync('poolnxt_', 'sync/poolnxt/Del_poolnxt_'+pool+'/request', 'poolnxt_'+stampit)
 dels(leaderip, 'ActPool', pool)
 dels(leaderip, 'sync/ActPool', pool)
 dosync('actpool_', 'sync/ActPool/Del_ActPool_'+pool+'/request', 'actpool_'+stampit)
 if str(get(leaderip, 'pools/'+pool)[0]) != '_1':
  dels(leaderip, 'pools/', pool)
 dels(leaderip, 'sync/pools', pool)
 dosync('pools_', 'sync/pools/Del_pools_'+pool+'/request', 'pools_'+stampit)
 giveupclock(pool, False)


def refreshactpool(mypools, poouids):
 # QSD5.325: ActPool/<pool> must be the id of the pool as it is on its disks: the take over imports by that id.  For a pool imported
 # here (and online, no reguid pending) a different stored id is replaced by the real one (and synced).  Test 656 found
 # ActPool/<pool> = an id that no disk carried, so the pool could not be taken over.
 # QSD5.339 (QC test 676): only a WRONG stored id is corrected.  An absent ActPool/<pool> is not created here: DGdestroyPool deletes
 # it, and while the destroy ran the pool was still imported here, so this put the destroyed pool's id back and the import loop
 # tried to import it for ever.  Nothing is done while this node runs a pool destroy or for a pool that was destroyed on purpose.
 if mypools and str(get(leaderip,'requests/DGdestroypool/'+myhost)[0]) != '_1':
  return
 for v in mypools:
  pool = v.get('name','')
  if 'pdhcp' not in pool or pool in str(poouids) or not poolishere(pool) or not poolonline(pool):
   continue
  try:
   guid = subprocess.run(['/sbin/zpool','get','-H','-o','value','guid',pool],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30).stdout.decode('utf-8').strip()
  except Exception:
   continue
  if not guid.isdigit():
   continue
  act = str(get(leaderip,'ActPool/'+pool)[0])
  if act == guid or 'not reachable' in act or act in ('_1', '') or tombstoned(leaderip, pool, guid):
   continue
  put(leaderip,'ActPool/'+pool,guid)
  dels(leaderip,'sync/ActPool', pool)
  dosync('actpool_', 'sync/ActPool/Add_'+pool+'_'+guid+'/request','actpool_'+str(stamp()))
  importlog(pool, 'ActPool refreshed from the imported pool: '+act+' -> '+guid)


def memberimportdir(pool, disks):
 # a directory of symlinks to the by-id devices (and their partitions) of the disks etcd lists in <pool>; '' when none is present
 import glob
 impdir = '/tmp/impdir-'+pool
 subprocess.run(['rm','-rf',impdir])
 os.makedirs(impdir, exist_ok=True)
 found = 0
 for name, d in disks.items():
  if d.get('pool') != pool:
   continue
  for key in ('actualdisk','zname','name'):
   dname = str(d.get(key,'')).replace('/dev/disk/by-id/','')
   if dname and dname != '_1':
    for dev in glob.glob('/dev/disk/by-id/'+dname+'*'):
     link = impdir+'/'+os.path.basename(dev)
     if not os.path.exists(link):
      os.symlink(dev, link)
      found += 1
 if found == 0:
  return ''
 return impdir

def zpooltoimport(*args):
 global leader, leaderip, myhost, myhostip, etcdip
 if args[0]=='init':
     leader = args[1]
     leaderip = args[2]
     myhost = args[3]
     myhostip = args[4]
     etcdip = args[5]
     initqueue(leaderip, myhost) 
     initgetpoolstoimport(leader,leaderip,myhost,myhostip)
     return
 poouids = get(etcdip,'poouids',myhost) 
 nextpools=get(leaderip, 'poolnxt', '--prefix') 
 if 'not reachable' in str(nextpools):
        return
 needtoimport=[ x for x in nextpools if myhost in str(x)] 
 pools = [v for k,v in getall(leaderip)['pools'].items()]
 mypools = [v  for v in pools if v['host'] == myhost ]
 if 'not reachable' in str(pools):
        return
 if '_1' in str(poouids):
    poouids = []
 for poo in poouids:
    print('poouids start')
    pool=poo[0].split('/')[1]
    # Ours is decided by the pool itself (owner property / imported here), not by the pools list of etcd: right after a
    # take over that list still names the old host for a few seconds, the marker was dropped in that window and the pool kept
    # its old id for ever (seen in QC test 14, QSD5.304: the returning node imported its stale leg and the data was lost).
    if not poolishere(pool) or tombstoned(leaderip, pool):
        dels(etcdip, 'poouids/'+pool)      # the pool is not ours any more (taken over elsewhere or deleted): nothing to retry here
        continue
    if poolonline(pool):
        cmdline = 'zpool reguid '+pool
        result = subprocess.run(cmdline.split(),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        with open('/root/poouids.log','a') as f:
            f.write(str(stamp())+' '+pool+' reguid rc='+str(result.returncode)+' '+result.stderr.decode('utf-8','replace')+'\n')
        if result.returncode == 0:
            print('done')
            cmdline="zpool get guid "+pool+" -H "
            guid=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').split()[2]
            dels(leaderip,'sync/ActPool', pool)
            put(leaderip,'ActPool/'+pool,guid)
            dosync('actpool_', 'sync/ActPool/Add_'+pool+'_'+guid+'/request','actpool_'+str(stamp()))
            dels(etcdip, 'poouids/'+pool) 
        else:
            print('pool not ready yet')
 refreshactpool(mypools, poouids)
 if myhost not in str(needtoimport):
  print(needtoimport)
  print('no need to import a pool here')
                  
 else:
  for poolline in needtoimport:
   pool = poolline[0].replace('poolnxt/','')
   # exact name: 'pool in str(pools)' was a substring test (a pool whose name is part of another pool's name, volume or disk
   # record was never imported)
   if pool in [v.get('name') for v in pools]:
    continue
   if foreignpool(pool):
    print('pool of another cluster, not imported', pool)
    dels(leaderip, 'poolnxt', pool)
    dels(leaderip, 'pools', pool)
    continue
   poolid = get(leaderip,'ActPool/'+pool)[0]
   if 'not reachable' in str(poolid):
    continue
   # QSD5.339 (QC test 676): a pool destroyed on purpose (deletedpool/<pool>, written by DGdestroyPool) is never imported; its
   # assignment, id and pools/ marker go at once (they were written back by the loops while the destroy ran).
   if tombstoned(leaderip, pool, poolid):
    giveup(pool, 'the pool was destroyed (deletedpool/'+pool+')')
    continue
   print('pool to be imported now', pool)
   if poolid == '_1':
    poolid = pool
   # Import only from the disks that are members of this pool (etcd), so a stale leg that kept the pool's name but was
   # detached while its node was away (old guid, free disk now) can never be imported as the pool and then be re-attached over.
   cmdline= '/usr/sbin/zpool import '+poolid
   impdir = memberimportdir(pool, getall(leaderip)['disks'])
   if impdir:
    cmdline= '/usr/sbin/zpool import -d '+impdir+' '+poolid
   # poolnxt/<pool> is the only trigger of this import: it is deleted only after the import worked (below).  It used to be deleted here,
   # before the import, so one failed first try (the disk session of the survivor was not up yet after a take over) orphaned the pool for ever.
   # QSD5.339: pools/<pool> (read as "this pool exists, owned by <host>": info/summary, selectimport) is written only after the
   # import worked (below); it was written before every try and deleted after every failed one, so it came and went every 9 s.
   print(cmdline)
   res = subprocess.run(cmdline.split(),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
   result = res.stdout.decode('utf-8')
   if res.returncode != 0 and poolid != pool and b'already exists' not in res.stderr:
    # QSD5.325 (QC test 656 step 5): ActPool/<pool> held an id that no disk carried any more, so this import failed every 9 s and the
    # pool was never taken over (its exported legs were then taken as spares by another pool).  Fall back to the pool NAME, but
    # only from the member directory (the disks etcd lists in this pool): a stale leg set elsewhere may carry the same name.
    why = res.stderr.decode('utf-8','replace').strip()
    if impdir:
     cmdline = '/usr/sbin/zpool import -d '+impdir+' '+pool
     res = subprocess.run(cmdline.split(),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
     importlog(pool, 'import by ActPool id '+poolid+' failed ('+why+'); by name from the member dir: rc='+str(res.returncode)+' '+res.stderr.decode('utf-8','replace').strip())
    else:
     importlog(pool, 'import by ActPool id '+poolid+' failed ('+why+'); no member dir, not imported by name; zpool import lists '+pool+' as '+','.join(scanids(pool) or []), once=True)
   sleep(1)
   cmdline= '/usr/sbin/zpool status  '
   result = subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8')
   print('result',result)
   if pool in result and poolonline(pool):
    giveupclock(pool, False)
    put(leaderip, 'pools/'+pool,myhost)
    dels(leaderip, 'poolnxt', pool )      # imported: the assignment is done
    # The pool is imported by its id (ActPool/<pool>), and a new id is given right after the import, so the next import
    # (by the id every node knows) finds only the devices that took part in THIS import: a disk that was away meanwhile
    # keeps the old id and can no longer be imported as the pool.  ZFS refuses 'zpool reguid' on a pool that is not healthy,
    # and after a take over the pool is degraded (the dead node's disk is missing) until the missing disk is replaced.
    # That refusal was ignored: the old id was stored again, nothing retried, and the next take over imported the stale
    # disk of the dead node and lost what had been written meanwhile.  Now a refused reguid keeps the old id published
    # and leaves a retry marker (poouids/<pool>) that the loop at the top of this function works off as soon as the pool is healthy.
    cmdline = 'zpool reguid '+pool
    result = subprocess.run(cmdline.split(),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if result.returncode == 0:
       print('done')
       cmdline="zpool get guid "+pool+" -H "
       guid=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').split()[2]
       dels(leaderip,'sync/ActPool', pool)
       put(leaderip,'ActPool/'+pool,guid)
       dosync('actpool_', 'sync/ActPool/Add_'+pool+'_'+guid+'/request','actpool_'+str(stamp()))
       dels(etcdip, 'poouids/'+pool) 
    else:
       print('reguid refused (pool not healthy yet), retried later:', result.stderr.decode('utf-8','replace'))
       put(etcdip, 'poouids/'+pool, myhost)

    # container flavour: the pool is visible in every node (one kernel), its owner is written on the pool
    if os.path.exists('/.dockerenv') or os.path.isdir('/sys/class/net/eth10'):
        subprocess.run(['/pace/cpoolowner.sh','set',myhost,pool])
    # the cache (L2ARC) must sit on the node that owns the pool: a cache disk of another -- or a lost -- node is
    # replaced by a local one.  DGsetPool did this for a manual import only; a pool taken over after its owner
    # died comes through here.
    try:
        res = subprocess.run(['/usr/bin/python3','/TopStor/fixcachelocality.py',leaderip,pool,myhost],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=120)
        with open('/root/fixcachelocality.log','a') as f:
            f.write(str(stamp())+' '+pool+' '+myhost+'\n'+res.stdout.decode('utf-8','replace')+'\n')
    except Exception as e:
        print('fixcachelocality failed:',e)
    put(etcdip, 'dirty/volume','0')
    #put(etcdip, 'poouids/'+pool,myhost)
    print('before sync')
    print('sync pools Add')
    dels(leaderip,'sync/pools', pool)
    dosync('pools_', 'sync/pools/Add_'+pool+'_'+myhost+'/request','pools_'+str(stamp()))
    print('pools_', 'sync/pools/Add_'+pool+'_'+myhost+'/request','pools_'+str(stamp()))
    print('After sync')
    #cmdline= 'systemctl restart zfs-zed  '
    #result = subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8')
   else:
    # not imported (yet): poolnxt stays, the next round (9 s) tries again; a pools/ marker of the former owner goes (as before)
    if str(get(leaderip, 'pools/'+pool)[0]) != '_1':
     dels(leaderip, 'pools/',pool)
    # QSD5.339: a pool that no disk carries is given up after GIVEUP_SECONDS: no member disk in etcd, 'zpool import' lists neither
    # its name nor its id, and every node of the cluster is ready (so every disk is visible).  A pool whose owner is down or still
    # coming back, an exported pool, an old label set of the pool: none of these is given up (they are listed, or a node is missing).
    nodisk = (not impdir) and clusterready()
    if nodisk:
     listed = scanids(pool, poolid if poolid != pool else None)
     nodisk = listed is not None and len(listed) == 0
    waited = giveupclock(pool, nodisk)
    if nodisk and waited >= GIVEUP_SECONDS:
     giveup(pool, 'no disk carries it (no member disk, not listed by zpool import, every node ready) for '+str(int(waited))+' s')

    
 if myhost != leader:
  return

 readies=get(etcdip,'ready','--prefix')
 hosts=get(leaderip,'host','/current')
 
 #pools = [poolinfo[0].split('/')[1]+'_'+poolinfo[1] for poolinfo in pools ]
 activepools = get(leaderip, 'ActPool','--prefix')
 # QSD5.337: 'zpool import' reads every disk.  With at most two ready nodes the next host of a pool in the registry does not depend
 # on the scan (it is the other node), so the scan only serves pools that are NOT in the registry; it is spaced out while nothing
 # changed and it found none that the rule below accepts (zfslabels.ScanGate; an old label set of a known pool, under another id,
 # is listed for ever and never accepted).  A pool that leaves the registry, a new ActPool id, a node that comes or goes, or a disk
 # that changes = scan in this round.
 registry = [str(v.get('name')) for v in pools]
 missing = [str(a) for a in activepools if str(a[0]).replace('ActPool/','') not in registry]
 gate = ScanGate('import', missing + ['ready '+str(r) for r in readies])
 found = False
 scanned = not (len(readies) <= 2 and gate.skip())
 if not scanned:
    notactivepools = []
 else:
    notactivepools = getpoolstoimport()
 cpools = pools
 for notpo in notactivepools:
    notpname = notpo['name']
    notpid = notpo['guid'] 
    if (notpname in str(activepools) and (notpid in str(activepools) or len(readies) == 1)) or notpname not in str(activepools):
        # QSD5.339: a label set of a pool that was destroyed on purpose (its name or its id, deletedpool/<pool>) is never adopted
        # (QC test 676: with its ActPool gone the old set of a deleted pool was imported, reguid'ed and healed with free disks)
        if tombstoned(leaderip, notpname, notpid):
            continue
        cpools = cpools + [notpo]
        found = found or notpname not in registry
    #if len(readies) == 1:
    #    dels(leaderip, 'ActPool/'+notpname)
 if scanned:
    gate.done(found)
 
 for poolinfo in cpools:
    pool = poolinfo['name']
    if 'pree' in pool:
     continue
    if pool not in str(needtoimport):
        nxthost=selecthost(poolinfo,readies)
        print('nxthosts',nxthost)
        poolnxt=get(leaderip,'poolnxt/'+pool)[0]
        # exact comparison: "poolnxt in str(nxthost)" was True for an EMPTY stored value ('' is a substring of every
        # string), so a pool whose poolnxt had been emptied was never assigned to a node again and never imported
        if poolnxt == nxthost:
            continue
        # QSD5.339: no next host for a pool that is being (or was) destroyed: the registry lists it until the destroy is over, and the
        # assignment written in that window made the import loop try to import the destroyed pool for ever
        if tombstoned(leaderip, pool, poolinfo.get('guid','')):
            continue
        print('adding')
        #dels(leaderip,'poolnxt/'+pool)
        put(leaderip,'poolnxt/'+pool,nxthost)
        print('sync poolnxt Add',nxthost,pool)
        dels(leaderip,'sync/poolnxt',pool)
        dosync('poolnxt', 'sync/poolnxt/Add_'+pool+'_'+nxthost+'/request','poolnxt_'+str(stamp()))
 return
     
       
if __name__=='__main__':
    import sys
    if len(sys.argv) == 5:
        leader=sys.argv[1]
        leaderip=sys.argv[2]
        myhost=sys.argv[3]
        myhostip=sys.argv[4]
    else:
        print('sysargv',len(sys.argv))
        cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py leader'
        leader=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
        cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py leaderip'
        leaderip=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
        cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py clusternode'
        myhost=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
        cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py clusternodeip'
        myhostip=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
    if leader == myhost:
        etcdip = leaderip 
    else:
        etcdip = myhostip
    initqueue(leaderip, myhost) 
    initgetpoolstoimport(leader,leaderip,myhost,myhostip)
    zpooltoimport('hi')
