#!/usr/bin/python3
import subprocess,sys, os
#from socket import gethostname as hostname
from levelthis import levelthis
from logqueue import queuethis, initqueue
from raidrank import getraidrank
from ast import literal_eval as mtuple
from etcdgetpy import etcdget as get
from etcdput import etcdput as put
from etcddel import etcddel as dels 
from fastselect import optimizedisks
from putzpool import putzpool, initputzpool
from copy import deepcopy
#from deltolocal import deltolocal as delstolocal
#from poolall import getall as getall
from allphysicalinfo import getall 
import poollegs
from zfslabels import Ctx, foreignreason, partlink, pendingimports, holdspares, LOG as LABELLOG
from time import sleep
from sendhost import sendhost
from time import time as stamp
#from syncpools import syncmypools
os.environ['ETCDCTL_API']= '3'
newop=[]
disksvalue=[]
usedfree=[]
myhost = '' 

def dosync(*args):
 global leader, leaderip, myhost, myhostip, etcdip
 put(leaderip, *args)
 put(leaderip, args[0]+'/'+leader,args[1])

def detachdead(pool, diskname):
    # QSD5.336: only a leg that the live pool shows dead (or an offline stub), and only while a real healthy leg stays
    tree, why = poollegs.live(pool)
    leaf = None
    if tree:
        leaf, why = poollegs.maydetach(tree, diskname, poollegs.lio())
    if not leaf:
        poollegs.note(pool+' '+diskname, 'not detached: '+why)
        return
    rc, out, err = poollegs.run(['/sbin/zpool', 'detach', pool, leaf['guid']], 60)
    poollegs.note(pool+' '+diskname, 'detached %s %s rc %s %s' % (leaf['state'], leaf['guid'], rc, err.strip()))

def solvefaultyreplace(raid):
    global leader, leaderip, myhost, myhostip, etcdip
    replacedict = dict()
    print('solving faulty replace')
    for disk in raid['disklist']:
        if 'replac' in disk['replacingroup'] and 'replac' not in disk['name']:
            if disk['replacingroup'] not in replacedict:
                replacedict[disk['replacingroup']] = list()
            replacedict[disk['replacingroup']].append(disk)
    flag = 0 
    off_disk = 0
    for replacegroup in replacedict:
        for disk in replacedict[replacegroup]:
            if 'OFF' in disk['status'] and 'dm-' in disk['name'] and off_disk == 1:
                detachdead(raid['pool'], disk['name'])
                flag = 1
                break 
            if 'OFF' in disk['status'] and 'dm-' in disk['name']:
                off_disk =1
            if 'UNAVA' in disk['status']:
                detachdead(raid['pool'], disk['actualdisk'])
                print('dddddddddd',disk)
                flag = 1
                break
    return flag
    
def mustattach(cmdline,disksallowed,raid):
   global leader, leaderip, myhost, myhostip, etcdip
   print('################################################')
   if len(disksallowed) < 1 : 
    return 'na'
   print('helskdlskdkddlsldssd#######################')
   cmd=cmdline.copy()
   spare=disksallowed
   print('spare',spare)
   print('###########################')
   spareplsclear=get(etcdip, 'clearplsdisk/'+spare['actualdisk'])
   spareiscleared=get(etcdip, 'cleareddisk/'+spare['actualdisk']) 
   if spareiscleared[0] != spareplsclear[0] or spareiscleared[0] == '_1':
    print('asking to clear')
    put(etcdip, 'clearplsdisk/'+spare['actualdisk'],spare['host'])
    dels(etcdip , 'cleareddisk/'+spare['actualdisk']) 
    hostip=get(etcdip, 'ready/'+spare['host'])
    z=['/TopStor/Zpoolclrrun',spare['actualdisk']]
    msg={'req': 'Zpool', 'reply':z}
    print(hostip[0], str(msg),'recvreply',myhost)
    sendhost(hostip[0], str(msg),'recvreply',myhost)
    print('returning')
    print('raid',raid)
    return 'wait' 
   dels(etcdip, 'clearplsdisk/'+spare['actualdisk']) 
   dels(etcdip, 'cleareddisk/'+spare['actualdisk']) 
   print('cmd',cmd)
   print('raidname',raid)
   if 'stripe' in raid['name']:
    print('############start attaching')
    cmd = cmd+[raid['disklist'][0]['name'],'/dev/disk/by-id/'+spare['name']] 
    print('thecmd',' '.join(cmd))
    res = subprocess.run(cmd,stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode !=0:
     print('somehting went wrong', res.stderr.encode())
    else:
     print(' the most suitable disk is attached')
    return
   dmcmd = 'zpool status '+raid['pool']
   dmstup = subprocess.run(dmcmd.split(),stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode('utf-8')
   if 'dm-' in dmstup:
    print('somthing wrong, there is already a stup found for this degraded group')
    return
   dmstup = 'dm-'+dmstup.split('dm-')[1].split(' ')[0]
   cmd = cmd+[dmstup, '/dev/disk/by-id/'+spare['name']] 
   res = subprocess.run(cmd,stdout=subprocess.PIPE, stderr=subprocess.PIPE) 
   #cmd = ['systemctl', 'restart', 'zfs-zed']
   #subprocess.run(cmd,stdout=subprocess.PIPE, stderr=subprocess.PIPE)
   with open('/root/dmproblem','w') as f:
    f.write('cmdline '+ " ".join(cmd)+'\n')
    f.write('result: '+res.stdout.decode()+'\n')
    f.write('result: '+res.stderr.decode()+'\n')
   print('result', res.stderr.decode())    
   #if int(res.stderr.decode()) == 0:
   dels('needtoreplace', spare['name'])
   return 
 
 
def norm(val):
 units={'B':1/1024**2,'K':1/1024, 'M': 1, 'G':1024 , 'T': 1024**2 }
 if type(val)==float:
  return val
 if val[-1] != 'B':
  return float(val) 
 else:
  if val[-2] in list(units.keys()):
   return float(val[:-2])*float(units[val[-2]])
  else:
   return float(val[:-1])*float(units['B'])



def getbalance(diskA,diskB,balancetype,hostcounts,onlinedisks=[]):
 global newop
 global leader, leaderip, myhost, myhostip, etcdip
  
 raidhosts=hostcounts.copy()
 w=0
 if 'free' in diskA['changeop']:
  w=1
########## Stripe  DiskA free policy: Any###################################
 if 'stripe' in diskB['raid']: # if stripe calcualte the 
  print('spare1')
  if norm(diskB['size']) > norm(diskA['size']):
   print('spare1_1')
   w=1000000
   return w
########## Stripe  DiskA free policy: Useability###############################
  if 'useable' in balancetype:
   print('spare1_2')
   sizediff=10*(norm(diskA['size'])-norm(diskB['size'])) # tendency to same size
   w+=sizediff+int(diskA['host'] in diskB['host'])
   return w
########## Stripe  DiskA free policy: Availability##############################
  else:
   print('spare1_3')
   sizediff=(norm(diskA['size'])-norm(diskB['size']))
   w+=sizediff+10*int(diskA['host'] in diskB['host'])    # tendency to otherhost
   return w
######### RAID DiskB online DiskA free policy: useability #####################
 elif 'free' in diskA['changeop'] and 'ONLINE' in diskB['status']:# DiskB online
  print('spar2')
  if 'useable' in balancetype:
   print('spar2_1')
   sizediff=(norm(diskA['size'])-norm(diskB['size'])) # tendency to same size
 ########### Mirror and DiskB online diskA free policy: useability ############
   if 'mirror' in diskB['raid']:    # useable type not to mirror large disks
    print('spar2_2')
    if norm(diskA['size']) > norm(diskB['size']):
     print('spar2_3')
     w=100002
     return w
    print('spar2_4')
    w+=10*sizediff+int(diskA['host'] in diskB['host'])
    return w
 ########### RAID and DiskB online diskA free policy: Availability #########
  else:
   print('spar2_5')
   minB=min(onlinedisks,key=lambda x:norm(x['size']))
   if norm(minB['size']) > norm(diskA['size']):
    print('spar2_6')
    w=1000000
    return w
   print('spar2_7')
   raidhosts[diskA['host']]+=1
   raidhosts[diskB['host']]-=1
   if 'raidz' in diskB['raid']:
    print('spar2_8')
    sizediff=norm(diskA['size'])-norm(diskB['size']) 
    if diskA['host']==diskB['host'] and norm(diskA['size']) >= norm(diskB['size']) :
     print('spar2_9')
     w=2200000
     return w
   if 'raidz1' in diskB['raid']:
    print('spar2_10')
    if raidhosts[diskA['host']] > 1:
     print('spar2_11')
     w=2000000
     return w
    elif raidhosts[diskA['host']]==1 and raidhosts[diskB['host']]<1:
     print('spar2_12')
     w=2100000
     return w
    elif raidhosts[diskA['host']]<=1 and raidhosts[diskB['host']] >=raidhosts[diskA['host']]:
     print('spar2_13')
     w+=sizediff+10*int(raidhosts[diskA['host']]-raidhosts[diskB['host']])
     return w
    else:
      print('spar2_14')
      print('Error',raidhosts)

   elif 'raidz2' in diskB['raid']:
    print('spar2_15')
    if raidhosts[diskA['host']] > 2:
     print('spar2_16')
     w=2000000
     return w
    elif raidhosts[diskA['host']]==2 and raidhosts[diskB['host']]<2:
     print('spar2_17')
     w=2100000
     return w
    elif raidhosts[diskA['host']]==1 and raidhosts[diskB['host']]<0:
     print('spar2_18')
     w=2200000
     return w
    elif raidhosts[diskA['host']]<=2 and raidhosts[diskB['host']] >=raidhosts[diskA['host']]:
     print('spar2_19')
     w+=sizediff+10*int(raidhosts[diskA['host']]-raidhosts[diskB['host']])
     return w
    else:
      print('spar2_20')
      print('Error',raidhosts)
    
 ########### Mirror and DiskB online diskA free policy: Availability #########
   elif 'mirror' in diskB['raid']:
    print('spar2_21')
    if raidhosts[diskA['host']]==2:
     w=3100000
     return w
    print('spar2_22')
    sizediff=norm(diskA['size'])-norm(diskB['size']) 
    if sizediff >= 0 and hostcounts[diskB['host']]==1:
     print('spar2_23')
     w=3200000
     return w
    print('spar2_24')
    w+=sizediff+10*int(diskA['host'] in diskB['host'])
    return w
########### RAID and DiskB online diskA in Raid policy: Any #########
 elif diskB['raid'] in diskA['raid'] and 'ONLINE' in diskB['status']:  
  print('spare3')
  sizediff=norm(diskA['size'])-norm(diskB['size']) 
 ########### Mirror and DiskB online diskA in Raid policy: Useability #########
  if 'useable' in balancetype:  # tendency not to take the large size
   print('spare3_1')
   if 'mirror' in diskB['raid']:
    print('spare3_2')
    w+=10*sizediff+int(diskA['host'] in diskB['host'])
    return w
 ########### RAID and DiskB online diskA in Raid policy: Availability ########
  else:
   print('spare3_3')
   if 'raidz' in diskB['raid']:
    w=3000000
    return w
   elif 'mirror' in diskB['raid']:
    print('spare3_4')
    w=3000000
    #w+=sizediff+10*int(diskA['host'] in diskB['host'])
    return w 
########### RAID DiskB Failed diskA free policy: Any ########
 elif 'free' in diskA['changeop'] and 'ONLINE' not in diskB['status']:
  print('spare4')
  minB=min(onlinedisks,key=lambda x:norm(x['size']))
  sizediff=norm(diskA['size'])-norm(minB['size']) 
  minB=min(onlinedisks,key=lambda x:norm(x['size']))
########### RAIDZ DiskB Failed diskA free policy: Any ########
  if 'raidz' in diskB['raid']:
   print('spare4_1')
   try:
    print('spare4_2')
    raidhosts[diskA['host']]+=1
   except:
    print('spare4_3')
    raidhosts[diskA['host']]=1
   print('spare4_4')
   minB=min(onlinedisks,key=lambda x:norm(x['size']))
   if norm(minB['size']) > norm(diskA['size']):
    print('spare4_5')
    w=1000000
    return w
   print('spare4_6')
   sizediff=norm(diskA['size'])-norm(diskB['size']) 
 ########### RAID DiskB Failed diskA free policy: Useability ########
  if 'useable' in balancetype:
   print('spare4_7')
   if 'raidz1' in diskB['raid']:
    print('spare4_8')
    w+=10*sizediff+int(raidhosts[diskA['host']]-1)
    return w
   elif 'raidz2' in diskB['raid']:
    print('spare4_9')
    w+=10*sizediff+int(raidhosts[diskA['host']]-2)
    return w
 ########### Mirror DiskB Failed diskA free policy: Useability ########
   elif 'mirror' in diskB['raid']:    # useable type not to mirror large disks
    print('spare4_10')
    if norm(diskA['size']) > norm(minB['size']):
     w=100002
     return w
   else:
    print('spare4_11')
    w+=sizediff+10*int(diskA['host'] in diskB['host'])
    return w
 ########### RAID DiskB Failed diskA free policy: Availability ########
  else:
   print('spare4_12')
 ########### Raidz and DiskB Failed diskA free policy: Availability #########
   if 'raidz1' in diskB['raid']:
    print('spare4_13')
    w=sizediff+10*int(raidhosts[diskA['host']]-1)
    return w
   elif 'raidz2' in diskB['raid']:
    print('spare4_14')
    w=sizediff+10*int(raidhosts[diskA['host']]-2)
    return w
   elif 'raidz3' in diskB['raid']:
    print('spare4_15')
    w=sizediff+10*int(raidhosts[diskA['host']]-3)
    return w
 ########### Mirror and DiskB Failed diskA free policy: Availability #########
   elif 'mirror' in diskB['raid']:
    print('spare4_16')
    w+=sizediff+10*int(raidhosts[diskA['host']] -1)
    return w
  
def selectthedisk(freedisks,raid,allraids,allhosts):
 global leader, leaderip, myhost, myhostip, etcdip
 weights=[]
 finalw=[]
 hostcounts=allhosts.copy()
 balancetype=get(etcdip, 'balancetype/'+raid['pool'])
 for disk in raid['disklist']:
  if 'ONLINE' in disk['status']:
   if disk['host'] in hostcounts.keys():
    hostcounts[disk['host']]+=1
   else:
    hostcounts[disk['host']]=1
 if 'stripe' not in raid['name'] and 'ONLINE' in raid['status']:
  for diskA in raid['disklist']:
   for diskB in raid['disklist']:
    if diskA['actualdisk'] not in diskB['actualdisk']:
     w=getbalance(diskA.copy(),diskB.copy(),balancetype,hostcounts.copy(),raid['disklist'].copy())
     finalw.append({'newd':diskA,'oldd':diskB,'w':w})
  for diskA in freedisks:
   for diskB in raid['disklist']:
    if diskA['actualdisk'] not in diskB['actualdisk']:
     w=getbalance(diskA,diskB,balancetype,hostcounts,raid['disklist'])
     finalw.append({'newd':diskA,'oldd':diskB,'w':w})
 elif 'stripe' in raid['name']:
  for diskA in freedisks:
   for diskB in raid['disklist']: 
    w=getbalance(diskA,diskB,balancetype,hostcounts)
    finalw.append({'newd':diskA,'oldd':diskB,'w':w})
 elif 'DEGRAD' in raid['status']:
  defdisks=[x for x in raid['disklist'] if 'ONLINE' not in x['status']]
  onlinedisks=[x for x in raid['disklist'] if 'ONLINE' in x['status']]
  for diskA in freedisks:
   for diskB in defdisks:
    #####################################################
    #I need to check why we are comparing a faulty disk instead of the others
    ######################################################
    w=getbalance(diskA,diskB,balancetype,hostcounts,onlinedisks)
    finalw.append({'newd':diskA,'oldd':diskB,'w':w})
 finalw=sorted(finalw,key=lambda x:x['w'])
 print('finalw',finalw[0])
 return finalw[0] 

 
def solvestriperaids(striperaids,freedisks,allraids):
 global leader, leaderip, myhost, myhostip, etcdip
 global usedfree
 sparefit={}
 for raid in striperaids:
  sparelist=selectthedisk(freedisks,raid,allraids,{})
  if len(sparelist) > 0:
   try:
    sparefit[sparelist['newd']['actualdisk']].append(sparelist)
   except:
    sparefit[sparelist['newd']['actualdisk']]=[]
    sparefit[sparelist['newd']['actualdisk']].append(sparelist)
 for k in sparefit:
  sparefit[k]=sorted(sparefit[k],key=lambda x:x['w'])
 for k in sparefit:
  oldd=sparefit[k][0]['oldd'] 
  newd=sparefit[k][0]['newd'] 
  olddpool=sparefit[k][0]['oldd']['pool'] 
 cmdline=['/sbin/zpool', 'attach','-f', olddpool]
 ret=mustattach(cmdline,newd,oldd)
 if 'fault' not in ret:
  usedfree.append(ret)
 return
 
def reattach(pool, diskname):
 """QSD5.340 (QC test 677 step 5): the dead leg's own disk is back (its node returned) but ZFS still looks for it under the stale
 path of the import (a node-local /dev/sdX1, now another disk): the leg is found by its ZFS label (poollegs.mayreattach) and
 re-attached - 'zpool online' of its disk name when its path is right, else 'zpool replace' of the leg's guid by its own disk (by-id name); it
 resilvers from the healthy legs.  Only a dead leg with a real healthy leg left, only the one disk that carries this pool's and
 this leg's label and that no leg holds.  True = handled here (the stub of QSD5.336 is then not considered)."""
 def check():
    pools = poollegs.imported()
    if not pools or pool not in pools:
        return None, 'the pool is not imported here (or zpool gave no answer)'
    trees = dict((p, poollegs.live(p)) for p in pools)
    if not trees[pool][0]:
        return None, trees[pool][1]
    if any(not t for t, w in trees.values()):
        return None, 'a pool imported here cannot be read now'
    disks = poollegs.lio()
    used = poollegs.inuse([t for t, w in trees.values()], disks)
    return poollegs.mayreattach(trees[pool][0], pools[pool], diskname, disks, lambda: poollegs.labels(disks, used), used)
 back, why = check()
 if not back:
    poollegs.note(pool+' '+diskname+' back', 'not re-attached: '+why)
    return False
 guid = back['leaf']['guid']
 if back['how'] == 'online':
    # by the disk's name (poollegs.wholename); the guid is right for a leg that is a plain partition (not a whole disk)
    for name in (back['path'], guid):
        rc, out, err = poollegs.run(['/sbin/zpool', 'online', pool, name], 60)
        poollegs.note(pool+' '+diskname+' back', 'its disk %s (%s, host %s) is back: zpool online %s rc %s %s' % (back['id'], back['dev'], back['host'], name, rc, err.strip()))
        if rc == 0:
            break
    sleep(3)
    back, why = check()
    if not back or back['leaf']['guid'] != guid:
        return True
 else:
    back, why = check()        # again right before the replace (the label reads take a moment)
    if not back or back['leaf']['guid'] != guid:
        poollegs.note(pool+' '+diskname+' back', 'not re-attached: '+(why or 'the leg changed'))
        return True
 why = partlink('scsi-'+back['id'])
 if why:
    poollegs.note(pool+' '+diskname+' back', 'not re-attached: '+why)
    return True
 cmdline2 = ['/sbin/zpool', 'replace', '-f', pool, guid, 'scsi-'+back['id']]
 rc, out, err = poollegs.run(cmdline2, 120)
 poollegs.note(pool+' '+diskname+' back', 'its disk %s (%s, host %s) is back: dead leg %s (%s, was %s) replaced by it rc %s %s' % (back['id'], back['dev'], back['host'], guid, back['leaf']['state'], back['leaf']['was'] or back['leaf']['name'], rc, err.strip()))
 return True

def solvedegradedraid(raid,diskname):
 global leader, leaderip, myhost, myhostip, etcdip
 if 'dm-' in str(diskname):
    return
 print('diskname', diskname)
 if 'replacing' in diskname:
    return
 # QSD5.336 (QC test 674 step 6): every step is decided on the LIVE pool (poollegs.py), not on the registry's disk list, which may be
 # older than the last action: only a dead leg of a node that is away gets a dm stub, and only while a real healthy leg stays.
 # A leg that is not found, healthy, already stubbed, or of a ready node is left alone, and the reason is logged.
 pool = raid['pool']
 def ask(check, name, *args):
    tree, why = poollegs.live(pool)
    return check(tree, name, *args) if tree else (None, why)
 if 'stripe' in raid['name']:
    leaf, why = ask(poollegs.maydetach, diskname, poollegs.lio())
    if not leaf:
        poollegs.note(pool+' '+diskname, 'not detached: '+why)
        return
    rc, out, err = poollegs.run(['/sbin/zpool', 'detach', pool, leaf['guid']], 60)
    poollegs.note(pool+' '+diskname, 'detached the dead leg %s rc %s %s' % (leaf['guid'], rc, err.strip()))
    return
 if reattach(pool, diskname):
    return
 ready = [str(x[0]).split('/')[1] for x in get(etcdip, 'ready/','--prefix') if str(x[0]).startswith('ready/')]
 if myhost not in ready:
    ready = []        # no (useful) answer of etcd
 leaf, why = ask(poollegs.maystub, diskname, ready, poollegs.lio(), poollegs.loadhosts())
 if not leaf:
    poollegs.note(pool+' '+diskname, 'left as it is: '+why)
    return
 dmstup = poollegs.zerostub()
 if not dmstup:
    poollegs.note(pool+' '+diskname, 'left as it is: no dm stub for certain')
    return
 # zpool import in zerostub() takes seconds: the leg is checked again right before the replace, by its guid
 leaf, why = ask(poollegs.maystub, leaf['guid'], ready, poollegs.lio(), poollegs.loadhosts())
 if not leaf:
    poollegs.note(pool+' '+diskname, 'left as it is: '+why)
    return
 diskuid = leaf['guid']
 cmdline2=['/sbin/zpool', 'replace','-f',pool, diskuid,'/dev/'+dmstup]
 rc, out, err = poollegs.run(cmdline2, 60)
 poollegs.note(pool+' '+diskname, 'dead leg %s (%s) -> stub %s rc %s %s' % (diskuid, leaf['state'], dmstup, rc, err.strip()))
 with open('/root/dmproblem','w') as f:
    f.write('cmdline '+ " ".join(cmdline2)+'\n')
    f.write('rc: '+str(rc)+'\n')
    f.write('result: '+out+err+'\n')
 if rc != 0:
    return
 sleep(2)
 poollegs.run(['/sbin/zpool', 'offline',pool,'/dev/'+dmstup], 60)
 sleep(2)
 # the replace detaches the dead leg by itself; only when it is still listed, dead, it is detached here
 leaf, why = ask(poollegs.maydetach, diskuid, {})
 if leaf:
    rc, out, err = poollegs.run(['/sbin/zpool', 'detach',pool,diskuid], 60)
    poollegs.note(pool+' '+diskuid, 'detached the dead leg rc %s %s' % (rc, err.strip()))
 return

def solvetheasks(needtoreplace):
    global leader, leaderip, myhost, myhostip, etcdip
    theasks = get(leaderip, 'ask/needtoreplace', '--prefix')
    for askleft,askright in theasks:
        freedisk = askright.split('/')[-2] 
        if freedisk in str(needtoreplace) and askleft.replace('ask/','') in str(needtoreplace):    ### ignore
            continue
        elif freedisk in str(needtoreplace) and askleft.replace('ask/','') not in str(needtoreplace): ### reject
            dels(leaderip, askleft)
        elif freedisk not in str(needtoreplace):    ##### accept
            put(leaderip, askleft.replace('ask/',''), askright)
   
    return
  
def spare2(*args):
 global newop
 global usedfree 
 global leader, leaderip, myhost, myhostip, etcdip
 if args[0]=='init':
        leader = args[1]
        leaderip = args[2]
        myhost = args[3]
        myhostip = args[4]
        etcdip = args[5]
        initqueue(leaderip, myhost) 
        #getall('init',leader, leaderip, myhost, myhostip, etcdip)
        return
 
 initputzpool(leader, leaderip, myhost, myhostip)
 putzpool()
 # QSD5.336: which node serves which leg, noted while the leg is there (a dead leg is stubbed only when its node is not ready)
 try:
    poollegs.keephosts([p for p, v in getall(leaderip)['pools'].items() if 'ree' not in p and str(v.get('host','')) == myhost])
 except Exception as e:
    print('keephosts', e)
 # QSD5.325 (QC test 656 step 5): no spare selection while a pool of the cluster is imported on no node but can be imported (a take
 # over or a stop is in progress): its legs are not in any imported pool yet and must not be taken as spares.  The take over
 # imports first.  A pool that stays importable but is never imported holds the spares for at most zfslabels.HOLDMAX seconds.
 # imported = reported by a node that is up (the last report of a lost node may still be in etcd)
 readyhosts = str(get(leaderip, 'ready', '--prefix'))
 pending, waiting = pendingimports(Ctx(leaderip), [p for p, v in getall(leaderip)['pools'].items() if 'pree' not in p and str(v.get('host','')) in readyhosts])
 if holdspares(pending, waiting):
    print('spare selection held, pools waiting for their import:', pending)
    return
 alloptimized = 'yes'
 needtoreplace = get(leaderip, 'needtoreplace', '--prefix') 
 if len(needtoreplace) > 0:
      alloptimized = 'no'
 if myhost == leader:
    solvetheasks(needtoreplace)
 needtoreplace = get(leaderip, 'needtoreplace', '--prefix') 
 myneedtoreplace = [x for x in needtoreplace if myhost in str(x) ] 
 exception = get(etcdip,'offlinethis','--prefix')
 print('it is needtoreplace',needtoreplace)
 for raidinfo in myneedtoreplace:
      alloptimized = 'no'
      allinfo = getall(leaderip) 
      print('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
      print('need to replace',raidinfo)
      poolname = raidinfo[0].split('/')[2]
      #if poolname in str(exception):
      # print('this pool should not be automatically healed ')
      # continue
      chkstatus = poollegs.run(['/sbin/zpool', 'status', poolname])[1]
      if 'resilvering' in chkstatus:
       print('this pool is in resilvering status, we should wait till it completes the resilving')
       continue
      print('hhhhhhhhhhhhhhhhhhhhhhi iam here')
      raidname = raidinfo[0].split('/')[-1]
      rmdiskname = raidinfo[1].split('/')[0]
      adiskname = raidinfo[1].split('/')[1]
      print('rmdisk:',rmdiskname)
      print('raidname:',raidname)
      print('adiskname:',adiskname)
      # QSD5.325: '-f' overrides ZFS's own "is part of exported pool" refusal, so the label of the new disk is checked right before
      # the replace/attach: a disk that carries a label of another pool the cluster knows (or that 'zpool import' lists) is refused
      why = foreignreason(adiskname, Ctx(leaderip), target=poolname)
      if why:
         print('refused: the new disk',adiskname,'for',poolname,'is not free:',why)
         try:
            with open(LABELLOG,'a') as f:
               f.write('%d replace refused: %s for %s %s: %s\n' % (stamp(), adiskname, poolname, raidname, why))
         except Exception:
            pass
         dels(leaderip,'ask/needtoreplace',adiskname)
         dels(leaderip,'needtoreplace',adiskname)
         continue
      if 'mirror-temp' in raidname:
         cmdline2=['/sbin/zpool', 'attach','-f', poolname, rmdiskname,adiskname]
      elif '_1' in rmdiskname:
         print(' the remove disk is not identified') 
         continue
      else:
        print('hhhhhhhhhhhhhhhhhhhhhhhrmdisk', rmdiskname)
        try:
            rmdiskname = allinfo['disks'][rmdiskname]['actualdisk']
        except:
            print('rmdisk',rmdiskname,'is not available, so starting over')
            dels(leaderip,'ask/needtoreplace',adiskname)
            dels(leaderip,'needtoreplace',adiskname)
            continue
            
        print('the rmdisk is healthy', rmdiskname)
        #cmdline2=['/sbin/zpool', 'status',poolname]
        #cpoolinfo=subprocess.run(cmdline2,stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()
        #cmdline2= 'dd if=/dev/zero of=/dev/disk/by-id/'+adiskname+' count=100 bs=1M status=progress'
        #writing=subprocess.run(cmdline2.split(),stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()
        #if rmdiskname in cpoolinfo:
        # QSD5.336: the leg is looked up in the live pool (the request may be older than the last change of the pool); in a degraded
        # vdev the new disk always takes the place of the dead leg or the stub, never of a healthy leg
        tree, why = poollegs.live(poolname)
        leaf = None
        if tree:
            leaf, why = poollegs.toreplace(tree, rmdiskname, poollegs.lio())
        if why:
            poollegs.note(poolname+' '+rmdiskname, ('replace by '+adiskname+': ' if leaf else 'not replaced by '+adiskname+': ')+why)
        if not leaf:
            dels(leaderip,'ask/needtoreplace',adiskname)
            dels(leaderip,'needtoreplace',adiskname)
            continue
        print('will do:', poolname, raidname, rmdiskname, leaf['guid'], adiskname)
        cmdline2=['/sbin/zpool', 'replace','-f',poolname, leaf['guid'],adiskname]
        print(cmdline2)
      forget=subprocess.run(cmdline2,stdout=subprocess.PIPE, stderr=subprocess.PIPE)
      print('forget',forget.returncode)
      print('cmdline2'," ".join(cmdline2))
      print('theresult',forget.stdout.decode())
      print('return code',forget.returncode)
      #if forget.returncode == 0: 
      #  dels(leaderip,'offline',poolname)
      dels(leaderip,'ask/needtoreplace',adiskname)
      dels(leaderip,'needtoreplace',adiskname)
      #cmd = ['systemctl', 'restart', 'zfs-zed']
      #subprocess.run(cmd,stdout=subprocess.PIPE, stderr=subprocess.PIPE)
      #dels(leaderip,'ask/needtoreplace',raidname)
      #dels(leaderip,'needtoreplace',raidname)
      #dosync('sync/needtoreplace/____/request','needtoreplace_'+str(stamp()))
      return
 freedisks=[]
 allraids=[]
 freeraids=[]
 hosts=get(etcdip, 'ready','--prefix')
 allhosts=set()
 allinfo = getall(leaderip) 
 alldisks = {}
 excludeddisks = ''
 for pool in allinfo['pools']:
    if 'ree' in pool:
        continue
    if allinfo['pools'][pool]['host'] not in myhost:
        continue
    if allinfo['pools'][pool]['changeop'] in ['ONLINE']:
        continue
    for raid in allinfo['pools'][pool]['raids']:
        print('raid:',pool)
        if allinfo['raids'][raid]['changeop'] in ['ONLINE']:
            continue
        for disk in allinfo['raids'][raid]['disklist']:
            if disk['changeop'] not in ['free','ONLINE']:
                print('iamhere',disk['name'])
                excludeddisks = excludeddisks+','+disk['name']
                if 'dm-' in disk['name']:
                    disk['host'] = myhost
                    continue
                alloptimized = 'no'
                solvedegradedraid(allinfo['raids'][raid],disk['name'])
 if myhost != leader:
    return 
 actives = str(get(leaderip, 'ready','--prefix'))
 for need in needtoreplace:
    needhost=need[0].split('/')[1]
    if needhost not in actives:
        dels(leaderip, need[0],need[1])
 needtoreplace = str(get(leaderip, 'needtoreplace', '--prefix') )+str(get(leaderip,'offline','--prefix'))
 for diskname in allinfo['disks']:
    disk = allinfo['disks'][diskname]
    if disk['changeop'] in ['free']:
       alldisks[disk['name']] = disk.copy() 
 for raidname in allinfo['raids']:
    raid = allinfo['raids'][raidname]
    if 'free' not in raid['name'] and raid['silvering'] == 'no':
        diskset = set(raid['disks'])
        faultyreplaceflag = 0
        faultyreplaceflag = solvefaultyreplace(raid)
        if faultyreplaceflag > 0:
            continue
        # QSD5.325: a free disk that is the former leg of ANOTHER pool (putzpool 'zfslabel') is kept to heal that pool (seen in the
        # local test of 656: P1 took pool2's returning leg while pool2 waited degraded for it)
        diskwindow = dict((k, v) for k, v in alldisks.items() if v.get('zfslabel', '') in ('', raid['pool']))
        for disk in raid['disklist']:
            if 'dm-' not in disk['name'] and disk['changeop'] in ['ONLINE']:
                diskwindow[disk['name']] = disk
        print('##################################################')
        print('optimizing raid:',raid['name'])
        print('its disks:',[x['name'] for x in raid['disklist']])
        print('exclude lst:',needtoreplace)
        bestdisks = optimizedisks(leaderip, raid, diskwindow, needtoreplace)
        toreplace = ''
        toplace = ''
        bestdiskset = set(bestdisks.split(','))
        toplace = bestdiskset - diskset
        toreplace = diskset - bestdiskset
        print('toreplace', toreplace)
        print('toplace', toplace)
        if diskset == bestdiskset or len(','.join(list(toplace))) == 0 :
            print('already optimized')
            continue 
        else:
                alloptimized = 'no'
                needtoreplace = needtoreplace+','+','.join(list(toplace))
                print('new arrangement')
                print('sssssssssssssssssssssssssssssss')
                print('bestdisk set',bestdiskset)
                print('old disk set',diskset)
                print('to replace',toreplace)
                print ('to place',  toplace)
                print(raid['disklist'][0]['name'])
                print('raidname:',raid['name'])
                print('sssssssssssssssssssssssssssssss')
                pool = raid['pool']
                host = raid['host']
                raidname = raid['name']
                if 'mirror-temp' in raidname:
                    toreplace = set()
                    toreplace.add(raid['disklist'][0]['name'])
                 #break
                for x in zip(list(toreplace),list(toplace)):
                    print(leaderip, 'needtoreplace/'+host+'/'+pool+'/'+raidname,x[0]+'/'+x[1])
                    put(leaderip, 'needtoreplace/'+host+'/'+pool+'/'+raidname,x[0]+'/'+x[1])
 
 if alloptimized == 'no':
    print('still not all are optimized in this node')
 else:
    print('all is optimized in this node')
    if len(exception) > 0 :
        dels(leaderip,'offline','--prefix') 
        stampit = str(stamp())
        dosync('sync/offlinethis/add/request','offlinethis_'+stampit)
        
 usedfree = []
 print('_alloptimized',alloptimized)
 return
 
 
 
if __name__=='__main__':
  leaderip = sys.argv[1]
  myhost = sys.argv[2]
  leader=get(leaderip, 'leader')[0]
  myhostip=get(leaderip,'ready/'+myhost)[0] 
  if myhost == leader:
   etcdip = leaderip
  else:
   etcdip = myhostip
  #getall('init',leader, leaderip, myhost, myhostip, etcdip)
  spare2(sys.argv[1:])
