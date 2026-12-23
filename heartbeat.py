#!/usr/bin/python3

import sys, os, subprocess
from etcdget import etcdget as get
from etcdput import etcdput as put 
from etcddel import etcddel as dels 
from time import sleep
from time import time as stamp
from time import monotonic
from threading import Thread

leader, leaderip, myhost, myhostip, nextleader, nextleaderip = '','','','','',''
etcd = ''
dev = 'enp0s8'
os.environ['ETCDCTL_API']= '3'


def dosync(*args):
  global etcd, leader ,leaderip, myhost, myhostip, nextleader, nextleaderip
  put(leaderip, *args)
  put(leaderip, args[0]+'/'+leader,args[1])
  return 




def splitnext(value):
 # nextlead/er is '<host>/<ip>', written by the leader (see leadernextlead).  Older branches wrote the bare
 # host name; a value without a host in it ('None', '_1', '-1') means there is no next leader.
 value = str(value)
 if 'dhcp' not in value:
  return '', ''
 parts = value.split('/')
 return parts[0], (parts[1] if len(parts) > 1 else '')

def getnextlead():
 # read only: a node never announces itself, the leader names the next leader and syncs it to every node
 global etcd, leader ,leaderip, myhost, myhostip, nextleader, nextleaderip
 nextleader, nextleaderip = splitnext(get(etcd,'nextlead/er')[0])
 if nextleader and not nextleaderip:
  nextleaderip = str(get(etcd,'ready/'+nextleader)[0])
 return nextleader , nextleaderip

readyseen = None

def leadernextlead(knowns):
 # LEADER ONLY.  The leader names the next leader: a node that has just become ready, or -- when the
 # current one is not a ready node any more (lost, evacuated, this node itself after a take over, None) --
 # another ready node.  It writes nextlead/er = '<host>/<ip>' and posts the sync request (the request and
 # the leader's own done mark), so the checksyncs looper of every node copies it into its local etcd.
 global etcd, leader ,leaderip, myhost, myhostip, readyseen
 others = [ (k[0].split('/')[1], str(k[1])) for k in knowns if 'ready/' in str(k[0]) and k[0].split('/')[1] != myhost ]
 names = [ o[0] for o in others ]
 new = [] if readyseen is None else [ o for o in others if o[0] not in readyseen ]
 readyseen = set(names)
 if len(others) == 0:
  return
 current = str(get(leaderip,'nextlead/er')[0])
 curhost, curip = splitnext(current)
 if len(new) > 0:
  choice = new[-1]
 elif curhost not in names:
  choice = others[-1]
 else:
  choice = [ o for o in others if o[0] == curhost ][0]
 value = choice[0]+'/'+choice[1]
 if current == value:
  return
 print('next leader is now', value, 'it was', current)
 put(leaderip, 'nextlead/er', value)
 dels(leaderip,'sync/nextlead/Add_er','--prefix')
 dosync('sync/nextlead/Add_er_'+choice[0]+'::'+choice[1]+'/request','nextlead_'+str(stamp()))

# A node is lost only when NOTHING of it answers for LOSTSECS seconds in a row (at least LOSTROUNDS probe rounds),
# on the cluster ip (leader) AND on its own node ip.  It used to be 2 tries of the cluster ip only (~3-5 s): a leader
# whose bond0 was re-activated by a share create (~3 s without addresses, test 649 step 1) was taken over while alive,
# and both nodes held the cluster ip (split-brain).
LOSTSECS = 12
LOSTROUNDS = 3

def answers(ip):
    # True when ip answers on the etcd port (nmap) or to ping; every probe has a timeout (an nmap without one hung for ever)
    ip = str(ip)
    if not ip or 'dhcp' in ip or '.' not in ip:
        return False
    res = ''
    try:
        cmdline='nmap --max-rtt-timeout 500ms -n -p 2379 '+ip
        res=subprocess.check_output(cmdline.split(),stderr=subprocess.STDOUT,timeout=10).decode('utf-8')
    except Exception:
        res = ''
    if ('Host is up' in res) or ('/tcp open' in res):
        return True
    try:
        subprocess.check_output(['ping','-c','1','-w','1',ip],stderr=subprocess.STDOUT,timeout=5)
        return True
    except Exception:
        return False

def confirmlost(host, ips):
    # probe every ip of host until one answers (not lost) or LOSTSECS/LOSTROUNDS of consecutive failures (lost)
    ips = [ str(ip) for ip in dict.fromkeys(ips) if ip and '.' in str(ip) ]
    start = stamp()
    rounds = 0
    while True:
        rounds += 1
        for ip in ips:
            if answers(ip):
                if rounds > 1:
                    with open('/root/heartproblem','a') as f:
                        f.write('\n'+str(stamp())+' '+host+' answers again on '+ip+' after '+str(rounds-1)+' failed rounds: not lost\n')
                return False
        if rounds >= LOSTROUNDS and stamp() - start >= LOSTSECS:
            with open('/root/heartproblem','a') as f:
                f.write('\n'+str(stamp())+' '+host+' '+' '.join(ips)+' no answer for '+str(int(stamp()-start))+'s ('+str(rounds)+' rounds)\n')
            return True
        sleep(1)

def clusteripanswered(clusterip):
    # duplicate address detection: does any OTHER machine still answer ARP for the cluster ip?  (True = yes, refuse)
    ip = str(clusterip).split('/')[0]
    if not ip or '.' not in ip:
        return False
    try:
        mine = subprocess.run(['ip','-o','-4','addr','show'],stdout=subprocess.PIPE).stdout.decode('utf-8')
        if (' '+ip+'/') in mine:
            return False
        route = subprocess.run(['ip','-o','-4','route','get',ip],stdout=subprocess.PIPE).stdout.decode('utf-8').split()
        if 'dev' not in route:
            return False
        dev = route[route.index('dev')+1]
        r = subprocess.run(['arping','-D','-c','3','-w','4','-I',dev,ip],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=10)
        return r.returncode != 0 and 'reply' in r.stdout.decode('utf-8').lower()
    except Exception:
        return False

def hostlost(host, hostip):
                global etcd, leader ,leaderip, myhost, myhostip, nextleader, nextleaderip
                with open('/root/heartproblem','a') as f:
                        f.write('nmap:\n'+host+' '+hostip)

                stampit = str(stamp())
                port = myport = '2379'
                # from this node's own etcd: asking the lost leader's etcd only waited 2 s for the timeout and returned nothing
                clusterip = get(etcd,'namespace/mgmtip')[0]
                if host == leader:
                    # take-over guard: before anything is changed, make sure the old leader is really gone.  If
                    # its node ip answers, or anybody still answers ARP for the cluster ip, refuse and stay a member.
                    leadernodeip = str(get(etcd,'ready/'+host)[0])
                    why = ''
                    if answers(leadernodeip):
                        why = 'its node ip '+leadernodeip+' answers'
                    elif clusteripanswered(leaderip):
                        why = 'the cluster ip '+leaderip+' is still answered (arping -D)'
                    if why:
                        print('take over refused:', host, why)
                        with open('/root/heartproblem','a') as f:
                            f.write('\n'+str(stamp())+' take over of '+host+' refused: '+why+'\n')
                        subprocess.run(['docker','exec','etcdclient','/TopStor/logmsg.py','Partfa05','warning','system',myhost,host],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                        return
                    dels(myhostip, 'pools',host)
                    dels(myhostip, 'vol',host)
                    print('leader lost. nextleader is ',nextleader, 'while my host',myhost)
                    nextleader, nextleaderip =  splitnext(get(etcd,'nextlead/er')[0])
                    if nextleader:
                        if not nextleaderip:
                            nextleaderip = myhostip if nextleader == myhost else str(get(etcd,'ready/'+nextleader)[0])
                        leader = nextleader 
                        put(myhostip,'leader',leader)
                    if myhost == nextleader:
                        cmdline='/pace/leaderlost.sh '+leader+' '+leaderip+' '+myhost+' '+myhostip+' '+nextleader+' '+nextleaderip+' '+clusterip+' '+host
                        result=subprocess.check_output(cmdline.split(),stderr=subprocess.STDOUT).decode('utf-8')
                        etcd = leaderip
                        dels(leaderip, 'sync/hostdown/'+host,'--prefix')
                        put(leaderip,'sync/hostdown/'+host+'_/request','hostdown_'+stampit)
                        put(leaderip,'sync/hostdown/'+host+'_/request/'+myhost,'hostdown_'+stampit)
                    put(etcd,'refreshdisown/'+myhost,'yes')
                    result='failed'
                    # wait for the cluster ip to answer again, but never for ever: after 5 minutes give up
                    # and go back to the main loop (it used to spin here, without a pause, until a restart)
                    waituntil = stamp() + 300
                    while 'ok' not in str(result):
                        if stamp() > waituntil:
                            print('no leader answers on', leaderip, 'after 5 minutes .... back to the main loop')
                            with open('/root/heartproblem','a') as f:
                                f.write('\nno new leader on '+leaderip+' after 300s\n')
                            break
                        sleep(1)
                        print('chceking new leader')
                        if answers(leaderip):
                            result = (host,'ok')
                        else:
                            result = (host,'lost')
                
                else:
                    dels(leaderip, 'pools',host)
                dels(etcd, 'cpuperf/'+host)
                cmdline='/pace/hostlost.sh '+leader+' '+leaderip+' '+myhost+' '+myhostip+' '+host
                result=subprocess.check_output(cmdline.split(),stderr=subprocess.STDOUT).decode('utf-8')
                dels(etcd,'ready/',host)
                dels(etcd, 'running/', host)
                # QSD5.344: exactly the lost host's own keys.  etcddel matches the value too: with 'host' as the prefix the
                # report of this node (hosts/<me>/current, its disk list names the lost host) was deleted as well, and
                # the pool page was empty until the next report
                for key in ('hosts/'+host+'/current', 'hostipsubnet/'+host):
                    dels(etcd, key, "'"+key+"'")
                dels(etcd, 'known/',host)
                dels(etcd, 'vol',host)
                dels(etcd, 'sync/hostdown',host)

# QSD5.344: a member that was silent for LOSTSECS and comes back WITHOUT a restart (VM paused, network cut) was declared lost:
# the leader dropped its ready/ key, its pools and its disks.  Only the node's start writes ready/ again, so it stayed
# half in the cluster for ever.  It asks for its own normal restart (rebootme, as a bond change does) instead of writing
# ready/ itself: it may hold stale pools, disks and etcd keys, and the start is what renews them.
DROPPEDEVERY = 15        # seconds between two looks
DROPPEDSECS = 60         # missing for so long, in every look (+300 s for each missing member before this one by name)
DROPPEDAGAIN = 3600      # at most one restart in this time
DROPPEDMARK = '/root/droppedrestart'
dropped = {'leader': '', 'since': 0}

def output(cmdline):
    try:
        return subprocess.run(cmdline,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5).stdout.decode('utf-8')
    except Exception:
        return ''

def iscontainer():
    # as TopStor/flavor.sh
    return os.path.exists('/.dockerenv') or os.path.exists('/run/.containerenv') or os.path.isdir('/sys/class/net/eth10')

def droppedmember():
    # True when this node has just asked for its restart.  dropped['leader'] is the leader under which this process saw the
    # node ready: a node that boots, joins or is set up was not ready yet, and after a leader change it starts again.
    now = monotonic()
    ldr = leader
    # the leader this node knows and the one the cluster address names must be the same, and it must be another node
    readies = []
    if ldr and myhost and ldr != myhost and str(get(myhostip,'leader')[0]) == ldr:
        readies = [ str(x[0]).split('/')[1] for x in get(leaderip,'ready/','--prefix') if str(x[0]).startswith('ready/') ]
    if ldr not in readies or str(get(leaderip,'leader')[0]) != ldr:
        dropped['since'] = 0
        return False
    if myhost in readies:
        dropped.update(leader=ldr, since=0)
        return False
    if dropped['leader'] != ldr:
        return False
    # still a member, and not one that is being evacuated (reset: the restart would wipe the node).  configured/ can be
    # missing for a good member; rebootmepls.sh then goes by /root/nodeconfigured, and wipes the node when that is not yes
    actives = dict( (str(x[0]).split('/')[1], str(x[1])) for x in get(leaderip,'ActivePartners/','--prefix') if str(x[0]).startswith('ActivePartners/') )
    configured = [ str(get(ip,'configured/'+myhost)[0]) for ip in (leaderip, myhostip) ] + [ output(['cat','/root/nodeconfigured']) ]
    if actives.get(myhost) != myhostip or 'reset' in str(configured) or not (configured[0] == 'yes' or configured[2].startswith('yes')):
        dropped['since'] = 0
        return False
    if not dropped['since']:
        dropped['since'] = now
        return False
    before = [ x for x in actives if x not in readies and x < myhost ]
    if now - dropped['since'] < DROPPEDSECS + 300*len(before):
        return False
    # this node holds the cluster address (it leads, or thinks so), or it is starting or going down: hands off.  Container
    # flavour: all nodes share one kernel, a restart with a pool imported can hang every node: not automatic there
    addresses = output(['ip','-o','-4','addr','show'])
    state = output(['systemctl','is-system-running'])
    why = ''
    if (' '+myhostip+'/') not in addresses or (' '+leaderip+'/') in addresses:
        why = 'the addresses of this node do not fit a member'
    elif 'running' not in state and 'degraded' not in state:
        why = 'the system is starting or going down'
    elif iscontainer():
        why = 'container flavour, restart it by hand'
    else:
        try:
            last = os.path.getmtime(DROPPEDMARK) if os.path.exists(DROPPEDMARK) else 0
            if abs(stamp() - last) < DROPPEDAGAIN:
                why = 'it was restarted for this less than '+str(DROPPEDAGAIN)+' s ago'
            else:
                with open(DROPPEDMARK,'w') as f:
                    f.write(ldr+'\n')
        except Exception as e:
            why = 'no restart mark: '+str(e)
    dropped['since'] = now + 600         # the next try, and the next line in the file, not before 10 minutes
    with open('/root/heartproblem','a') as f:
        f.write('\n'+str(stamp())+' '+myhost+' is not ready any more for the leader '+ldr+': '+('no restart, '+why if why else 'restart asked')+'\n')
    if why:
        return False
    put(leaderip,'rebootme/'+myhost,'pls_fromheartbeat')
    return True

def droppedlooper():
    # its own thread: the watch over the leader below never waits for these reads
    while True:
        sleep(DROPPEDEVERY)
        try:
            droppedmember()
        except Exception as e:
            print('droppedmember', e)

def heartbeat(*args):
    global etcd, leader ,leaderip, myhost, myhostip
    cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py leader'
    leader=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
    cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py leaderip'
    leaderip=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
    cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py clusternode'
    myhost=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
    cmdline='docker exec etcdclient /TopStor/etcdgetlocal.py clusternodeip'
    myhostip=subprocess.run(cmdline.split(),stdout=subprocess.PIPE).stdout.decode('utf-8').replace('\n','').replace(' ','')
    nochange = 1
    knownsn =  0
    port = myport = '2379'
    if myhost == leader:
        etcd = leaderip
    else:
        etcd = myhostip
    nextleader, nextleaderip = getnextlead()
    Thread(target=droppedlooper, daemon=True).start()
    while True:
        print('looping')
        sleep(1)
        tries = 0
        while tries < 8:
            knowns = get(etcd, 'ready','--prefix')
            if 'dhcp' in str(knowns):
                tries = 10
                break
            tries +=1
        if len(knowns) == knownsn and knownsn == 1:
            print('only one host is running..,,will do nothing')
            continue
        knownsn = len(knowns)
        if tries < 10: 
           # this node's etcd gave no 'ready' list: a take over only when the leader itself is confirmed lost
           if myhost != leader and confirmlost(leader, [leaderip, str(get(myhostip,'ready/'+leader)[0])]):
               hostlost(leader, leaderip)
           continue
        elif myhost == leader:
           leadernextlead(knowns)
        for known in knowns:
            host = known[0].split('/')[1]
            if host == myhost:
                continue
            if host == leader:
                hostip = leaderip
            else:
                hostip = known[1]
            print('nmapping')
            # the leader: its cluster ip AND its own node ip (ready/<leader>); a member: its node ip
            if confirmlost(host, [hostip, str(known[1])]):
                with open('/root/heartproblem','a') as f:
                        f.write('OK:\n'+host+' '+hostip+' lost\n')
                hostlost(host, hostip)
                break
    print(leader ,leaderip, myhost, myhostip)
    return leader ,leaderip, myhost, myhostip

 


if __name__=='__main__':

 print(leader ,leaderip, myhost, myhostip)
 heartbeat(*sys.argv)
