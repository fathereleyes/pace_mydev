#!/usr/bin/python3
# activeusers.py: the client connections of the shares THIS node serves, for the API volumes/connections (fapi.py getconns).
#  SMB   : the containers CIFS-<ip> / HOMEE-<ip> (any case): smbstatus -b (pid -> user, client address) joined on the pid with
#          smbstatus -S (pid -> service = share = volume)
#  NFS   : the containers NFS-<ip>: the nfsd clients of the container (/proc/fs/nfsd/clients/*/info, NFSv4) and the established
#          tcp peers of port 2049 (NFSv3 too); container ip -> volume(s) from etcd volumes/NFS/<this host>/...
#  iSCSI : the LIO targets in configfs: per ACL the logged in sessions (initiator iqn, client address); the cluster's own disk
#          targets (iqn....:t1) are left out; target lun backstore <dev>-<host>-<volume> -> volume of etcd volumes/ISCSI/<this host>
# One key per host and volume: connections/<host>/<volume> = json list of {volume, user, device (= client ip), proto}.
# A key is written only when its value changed and deleted when the volume has no client any more (or is gone); the leader
# also drops the keys of hosts that are not in the cluster any more (and the keys of the old connections/user|dev format).
# Usage: activeusers.py [<leader> <myhost> [<leaderip>]]   (zfsping.py runs it every ~15 s through activeusersproc)
import sys, os, re, json, glob
import subprocess
from etcdgetpy import etcdget as get
from etcdput import etcdput as put
from socket import gethostname as hostname

os.environ['ETCDCTL_API'] = '3'
IPRE = re.compile(r'^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$')
CFS = '/sys/kernel/config/target/iscsi'


def run(cmd, secs=10):
 # every docker call is bounded: a hung share container must not hold zfsping's other tasks
 try:
  return subprocess.run(['timeout', str(secs)] + cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode('utf-8', 'replace')
 except Exception:
  return ''


def delkey(etcdip, key):
 try:
  subprocess.run(['etcdctl', '--endpoints=http://'+etcdip+':2379', 'del', key], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
 except Exception:
  pass


def prefixget(etcdip, key):
 res = get(etcdip, key, '--prefix')
 return [x for x in res if isinstance(x, tuple)]


def myvolumes(etcdip, myhost):
 # {prot: [(volume, ip)]} of the volumes this host owns
 vols = {}
 for key, val in prefixget(etcdip, 'volumes/'):
  k = key.split('/')
  if len(k) < 5 or k[2] != myhost:
   continue
  ip = next((f for f in val.split('/') if IPRE.match(f)), '')
  vols.setdefault(k[1].upper(), []).append((k[4], ip))
 return vols


def smbconns(ctr):
 users = {}
 for line in run(['docker', 'exec', ctr, 'smbstatus', '-b']).split('\n'):
  f = line.split()
  if len(f) >= 4 and f[0].isdigit():
   m = re.search(r'\(ipv4:([\d.]+):\d+\)', line) or re.search(r'\(ipv6:\[?([0-9a-fA-F:.]+?)\]?:\d+\)', line)
   users[f[0]] = (f[1], m.group(1) if m else f[3])
 conns = []
 for line in run(['docker', 'exec', ctr, 'smbstatus', '-S']).split('\n'):
  f = line.split()
  if len(f) >= 3 and f[1].isdigit() and f[0].upper() != 'IPC$':
   user, ip = users.get(f[1], ('', f[2]))
   conns.append((f[0], user, ip))
 return conns


def nfsclients(ctr):
 ips = set()
 out = run(['docker', 'exec', ctr, 'sh', '-c', 'cat /proc/fs/nfsd/clients/*/info 2>/dev/null'])
 for block in out.split('clientid:'):
  m = re.search(r'address:\s*"\[?([0-9a-fA-F:.]+?)\]?:\d+"', block)
  st = re.search(r'status:\s*(\S+)', block)
  if m and (st is None or st.group(1) in ('confirmed', 'courtesy')):
   ips.add(m.group(1))
 out = run(['docker', 'exec', ctr, 'sh', '-c', "ss -tnH state established '( sport = :2049 )' 2>/dev/null"])
 for line in out.split('\n'):
  f = line.split()
  if len(f) >= 4:
   ips.add(f[-1].rsplit(':', 1)[0].strip('[]').replace('::ffff:', ''))
 return ips


def iscsiconns(myhost, luns):
 # luns: [(volume, ip)] of this host -> [(volume, initiator, client ip)]
 conns = []
 for tgt in glob.glob(CFS+'/iqn*'):
  if tgt.endswith(':t1'):
   continue                        # the cluster's own disk targets (node initiators)
  for tpg in glob.glob(tgt+'/tpgt_*'):
   vols = set()
   for link in glob.glob(tpg+'/lun/lun_*/*'):
    if os.path.islink(link):
     store = os.path.basename(os.readlink(link))
     vols.update(v for v, ip in luns if store.endswith('-'+v) and ('-'+myhost+'-') in store)
   if not vols:
    continue
   for info in glob.glob(tpg+'/acls/*/info'):
    try:
     with open(info) as f:
      text = f.read()
    except Exception:
     continue
    for sess in text.split('InitiatorName:')[1:]:
     words = sess.split()
     if not words or 'LOGGED_IN' not in sess:
      continue
     addrs = re.findall(r'Address\s+\[?([0-9a-fA-F:.]+?)\]?\s', sess) or ['']
     for vol in vols:
      for addr in addrs:
       conns.append((vol, words[0], addr))
 return conns


def activeusers(leader, myhost, leaderip=None):
 if leaderip is None:
  from etcdgetlocalpy import etcdget as getlocal
  leaderip = getlocal('leaderip')[0]
 vols = myvolumes(leaderip, myhost)
 entries = {}

 def add(vol, user, ip, proto):
  e = {'volume': vol, 'user': user, 'device': ip, 'proto': proto}
  if e not in entries.setdefault(vol, []):
   entries[vol].append(e)

 for ctr in run(['docker', 'ps', '--format', '{{.Names}}']).split():
  kind, _, cip = ctr.partition('-')
  kind = kind.upper()
  if kind in ('CIFS', 'HOMEE'):
   for share, user, ip in smbconns(ctr):
    add(share, user, ip, 'SMB')
  elif kind == 'NFS':
   nvols = [v for v, ip in vols.get('NFS', []) if ip == cip]
   if not nvols:
    env = run(['docker', 'inspect', '-f', '{{range .Config.Env}}{{println .}}{{end}}', ctr])
    m = re.search(r'^SHARED_DIRECTORY=(.+)$', env, re.M)
    nvols = [m.group(1).rstrip('/').split('/')[-1]] if m else []
   ips = nfsclients(ctr) if nvols else set()
   for vol in nvols:
    for ip in sorted(ips):
     add(vol, '', ip, 'NFS')
 for vol, ini, ip in iscsiconns(myhost, vols.get('ISCSI', [])):
  add(vol, ini, ip, 'iSCSI')

 want = {'connections/'+myhost+'/'+v: json.dumps(sorted(e, key=lambda x: (x['proto'], x['device'], x['user'])))
         for v, e in entries.items()}
 have = dict(prefixget(leaderip, 'connections/'+myhost+'/'))
 for key, val in want.items():
  if have.get(key) != val:
   put(leaderip, key, val)
 for key in have:
  if key not in want:
   delkey(leaderip, key)
 if myhost == leader:
  hosts = [k.split('/')[1] for k, v in prefixget(leaderip, 'ready/') if len(k.split('/')) == 2]
  if myhost in hosts:
   for key, val in prefixget(leaderip, 'connections/'):
    if key.split('/')[1] not in hosts:
     delkey(leaderip, key)
 return entries


if __name__ == '__main__':
 if len(sys.argv) > 2:
  leader = sys.argv[1]
  myhost = sys.argv[2]
  leaderip = sys.argv[3] if len(sys.argv) > 3 else None
 else:
  from etcdgetlocalpy import etcdget as getlocal
  leader = getlocal('leader')[0]
  myhost = getlocal('clusternode')[0] or hostname()
  leaderip = getlocal('leaderip')[0]
 print(json.dumps(activeusers(leader, myhost, leaderip)))
