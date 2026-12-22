#!/usr/bin/python3
import sys, os
os.environ['ETCDCTL_API']= '3'
  
def getraidrank(raid, removedisk, adddisk):
 ####raidraink = (name, location(0 is best), size (0) is best)
 #print('removedones',removedisk)
 raidrank = (0,0) 
 raidhosts = set()
 raiddsksize = adddisk['size']
 sizerank = 0
 hostdic = dict()
 raidlist = raid['disklist']
 if removedisk['name'] != adddisk['name']:
  raidlist = raidlist + list([adddisk]) 
 for disk in raidlist:
  if disk['name'] == removedisk['name'] and disk['name'] != adddisk['name']:
   continue
  if ('F' or 'moved') in disk['changeop'] :
   continue
  if disk['host'] not in hostdic:
   hostdic[disk['host']] = 0
  hostdic[disk['host']] += 1
  #raidhosts.add(disk['host'])
  if raiddsksize != disk['size']:
   sizerank = 1
 #print('##################')
 #print('hostdic',hostdic)
 #print('removedisk',removedisk)
 #print('raidname',raid['name'])
 #print('lenghts',len(raid['disklist']+list([adddisk])))
 hostset = set()
 hostrank = 0  
 balance = 0
 for host in hostdic:
  if '_1' in host:
    hostdic[host] = 1000000
  balance += hostdic[host]*hostdic[host]
  hostset.add(hostdic[host]*hostdic[host])
 #balance = len(raid['disklist'])%len(hostdic) 
 #print('balance,noofDisks, len(hostdic),issamesize',balance, len(raid['disklist']),len(hostdic),sizerank)
 #print('##################')
 if balance == 0 and len(hostset) == 1 and len(hostdic) > 1:
  hostrank = 0
 else:
  hostrank = -1
 ###### ranking: no. of hosts differrence, and 1 for diff disk size found
 #hostrank = len(raidhosts)-len(raid['disklist'])
 #raid['raidrank'] = (hostrank, sizerank)
 raid['raidrank'] = (balance, sizerank)
 return raid 

# QSD5.343: the pool card (topstorweb PoolCard.jsx) reads raidrank[0] < 0 as "not balanced".  getraidrank gives a score to compare
# disk choices (smaller is better, never negative), so allphysicalinfo.py puts this value in its place for the API:
# 0 = the same number of working legs on each of at least two nodes, -1 = not balanced
def balancerank(raid):
 # one-disk cache/log/spare groups hold no copy of the data: they do not make a pool unbalanced
 if raid['name'].startswith(('cache','log','spare')):
  return 0
 hosts = [disk['host'] for disk in raid['disklist'] if 'F' not in disk['changeop']]
 counts = set(hosts.count(host) for host in hosts)
 if '_1' in hosts or 'UNAVAIL' in hosts or len(set(hosts)) < 2 or len(counts) != 1:
  return -1
 return 0 if len(raid['disklist']) % len(set(hosts)) == 0 else -1

  
 
 
if __name__=='__main__':
 getraidrank(*sys.argv[1:])
