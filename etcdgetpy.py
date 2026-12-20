#!/usr/bin/python3
import subprocess,sys, os
import json
from time import sleep, monotonic
from checkleader import checkleader

dev = 'enp0s8'
os.environ['ETCDCTL_API']= '3'

_nohttp = {}           # etcd address: until when this process uses etcdctl for it (60 s after an HTTP read that gave no good answer)

class _Out:
 def __init__(self, out):
  self.stdout = out

def _range(etcd, key, prefix):
 # QSD5.337: the same read over etcd's own HTTP interface, as the bytes 'etcdctl get' prints ("key\nvalue\n" per entry), or None.
 # The loops start about 1000 etcdctl a minute, 35 ms of CPU each: a third of a small node at idle.  heartbeat.py, the failover
 # watch, has its own reader (etcdget.py) and still starts etcdctl.
 if _nohttp.get(etcd, 0) > monotonic() or prefix not in ('', '--prefix') or not isinstance(key, str) or key == '':
  return None
 import http.client
 from base64 import b64encode, b64decode
 conn = None
 try:
  k = key.encode()
  q = {'key': b64encode(k).decode()}
  if prefix:
   q['range_end'] = b64encode(k[:-1]+bytes([k[-1]+1])).decode()
  conn = http.client.HTTPConnection(etcd, 2379, timeout=0.5)
  conn.connect()
  conn.sock.settimeout(3)
  conn.request('POST', '/v3/kv/range', json.dumps(q))
  res = conn.getresponse()
  body = json.loads(res.read().decode())
  if res.status != 200 or 'header' not in body or body.get('more'):
   raise ValueError('no range answer')
  return _Out(b''.join(b64decode(e['key'])+b'\n'+b64decode(e.get('value',''))+b'\n' for e in body.get('kvs',[])))
 except Exception:
  _nohttp[etcd] = monotonic()+60
  return None
 finally:
  if conn is not None:
   conn.close()

def etcdctl(etcd, key,prefix):
 result = _range(etcd, key, prefix)
 if result is not None:
  return result
 cmdline=['etcdctl','--user=root:YN-Password_123','--endpoints=http://'+etcd+':2379','get',key,prefix]
 cmdline=['etcdctl','--endpoints=http://'+etcd+':2379','get',key,prefix]
 result=subprocess.run(cmdline,stdout=subprocess.PIPE)
 return result 
 
def _lines(result):
 # etcdctl prints "key\nvalue\n" per entry; an EMPTY value is an empty line that has to stay a line.  Collapsing "\n\n" (as it
 # was done) made every entry after a key with an empty value pair up shifted (value of the entry before = key of the next),
 # so a pool listed after an emptied poolnxt key was never seen by the import loop.
 out = str(result.stdout.decode())
 if out.endswith('\n'):
  out = out[:-1]
 return out.split('\n') if out != '' else []

def etcdget(etcd, key, prefix=''):
 result = etcdctl(etcd, key,prefix) if prefix in ('','--prefix') else None     # with a filter only the read below counts
 z=[]
 try:
  if(prefix =='--prefix'):
   mylist=_lines(result)
   zipped=zip(mylist[0::2],mylist[1::2])
   for x in zipped:
    z.append(x) 
  elif(prefix == ''):
   if len(str(result.stdout).split(key)) > 2 :	
    z.append(key.join(str(result.stdout).split(key)[1:])[2:][:-3])
   else:
    z.append((str(result.stdout).split(key)[1][2:][:-3]))
  else:
   result = etcdctl(etcd,key,'--prefix')
   mylist=_lines(result)
   zipped=zip(mylist[0::2],mylist[1::2])
   for x in zipped:
    if prefix in str(x):
     z.append(x)
   if(len(z) == 0):
     z.append('_1')
 except:
  z.append('_1')
 return z
if __name__=='__main__':
 etcdget(*sys.argv[1:])
