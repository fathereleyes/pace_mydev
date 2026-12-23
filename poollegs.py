#!/usr/bin/python3
# QSD5.336 (QC test 674 step 6): what the LIVE pool says about its legs, for the spare selection (selectspare.py).
# The spare selection used to act on the disk list of the registry (seconds old) and looked the vdev guid up in a flat list of 'zdb -C'
# lines: a disk name that was no longer in the config gave the LAST guid of the pool, i.e. a healthy leg, which was then replaced by a
# dm 'zero' stub and detached - the last copy of the data was gone and the pool was suspended.  Here every decision is taken from a
# fresh 'zpool status' of the imported pool: name, guid and state of a leg come from the same line; any doubt = a reason = do nothing.
import os, re, subprocess, json
from time import time as stamp

ZPOOL = '/sbin/zpool'
LOG = '/root/sparedecisions.log'
STATE = '/root/sparedecisions.state'
HOSTS = '/root/leghosts.json'      # {leg guid: host that serves the disk}, kept while the leg is there, read when it is gone
DEAD = ('UNAVAIL', 'FAULTED', 'REMOVED')
GROUP = re.compile(r'^(mirror|raidz[123]?|draid\S*|replacing|spare)-\d+$')


def run(args, t=30):
    """(rc, stdout, stderr) and never longer than t seconds: a zpool command on a suspended pool sleeps in the kernel (D state) and
    cannot be killed, so it is left behind instead of being waited for ('timeout' and subprocess.run(timeout=) both wait for it)"""
    try:
        p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except Exception as e:
        return 127, '', str(e)
    try:
        out, err = p.communicate(timeout=t)
        return p.returncode, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace')
    except subprocess.TimeoutExpired:
        p.kill()
        return 124, '', 'no answer in %s s: %s' % (t, ' '.join(args))


def note(key, text):
    """a line in LOG, once per key as long as the text stays the same (the spare selection runs every few seconds)"""
    print('spare decision:', key, text)
    try:
        with open(STATE) as f:
            seen = json.load(f)
    except Exception:
        seen = {}
    if seen.get(key) == text:
        return
    try:
        seen[key] = text
        with open(STATE, 'w') as f:
            json.dump(dict(list(seen.items())[-200:]), f)
        with open(LOG, 'a') as f:
            f.write('%d %s: %s\n' % (stamp(), key, text))
    except Exception:
        pass


def rows(out):
    """[(depth, name, state, was)] of the config part of one pool's 'zpool status'; the pool itself is the first row"""
    res, on = [], False
    for line in out.split('\n'):
        if line.startswith('errors:'):
            break
        w = line.split()
        if w[:2] == ['NAME', 'STATE']:
            on = True
            continue
        if not on or not w:
            continue
        body = line.lstrip('\t')
        was = line.split(' was ', 1)[1].split()[0] if ' was ' in line else ''
        res.append(((len(body) - len(body.lstrip(' '))) // 2, w[0], w[1] if len(w) > 1 else '', was))
    return res


def build(pout, gout):
    """(tree, '') from the output of 'zpool status -P' and 'zpool status -g' of one pool, (None, reason) when they do not fit"""
    p, g = rows(pout), rows(gout)
    if len(p) < 2 or len(p) != len(g) or [(x[0], x[2]) for x in p] != [(x[0], x[2]) for x in g]:
        return None, 'zpool status -P and -g do not show the same configuration'
    tree = {'name': p[0][1], 'state': p[0][2], 'scan': '', 'tops': []}
    for line in pout.split('\n'):
        if line.strip().startswith('scan:'):
            tree['scan'] = line.strip()[5:].strip()
    stack = []
    for (depth, name, state, was), (_, guid, _, _) in zip(p[1:], g[1:]):
        if depth == 0:        # logs / cache / spares / special: not the data legs
            break
        if not guid.isdigit():
            return None, 'no guid for ' + name
        node = {'name': name, 'guid': guid, 'state': state, 'was': was, 'group': bool(GROUP.match(name)), 'kids': []}
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if stack:
            stack[-1][1]['kids'].append(node)
        elif depth == 1:
            tree['tops'].append(node)
        else:
            return None, 'unexpected layout at ' + name
        stack.append((depth, node))
    return (tree, '') if tree['tops'] else (None, 'no data vdev')


def live(pool):
    """(tree, '') of the pool imported here as it is now, (None, reason) when it cannot be read for certain"""
    outs = []
    for opt in ('-P', '-g', '-P'):
        rc, out, err = run([ZPOOL, 'status', opt, pool])
        if rc != 0:
            return None, 'zpool status %s rc %s %s' % (opt, rc, err.strip()[:120])
        outs.append(out)
    if rows(outs[0]) != rows(outs[2]):
        return None, 'the configuration is changing'
    return build(outs[0], outs[1])


def leaves(node):
    return [node] if not node['group'] else [x for k in node['kids'] for x in leaves(k)]


def isstub(leaf):
    return 'dm-' in leaf['name'] or 'dm-' in leaf['was']


def healthy(leaf):
    return leaf['state'] == 'ONLINE' and not isstub(leaf)


def lio(text=None):
    """{'sdX': (scsi id, host)} of the cluster disks this node sees ('lsscsi -is')"""
    if text is None:
        text = run(['/bin/lsscsi', '-is'])[1]
    res = {}
    for line in text.split('\n'):
        w = line.split()
        if 'LIO' in line and len(w) > 6 and w[5].startswith('/dev/') and '-' in w[3]:
            res[w[5][5:]] = (w[6], w[3].split('-', 1)[1])
    return res


def devof(path, real=os.path.realpath):
    """'sdX' of a leg's path ('' when there is no such device now)"""
    if not path.startswith('/dev/'):
        return ''
    m = re.match(r'^/dev/(sd[a-z]+)\d*$', real(path))
    return m.group(1) if m else ''


def wholename(path):
    """the disk of a leg's partition path: /dev/disk/by-id/scsi-<id>-part1 -> /dev/disk/by-id/scsi-<id>, /dev/sdq1 -> /dev/sdq.
    'zpool online' of a whole-disk leg takes this name only: with autoexpand=on (every pool of the product) it opens the name it
    was given to look for new space, so a vdev guid ends with 'no such device in pool' before the kernel is asked (QSD5.343)"""
    return re.sub(r'^(/dev/disk/.*)-part1$|^(/dev/sd[a-z]+)1$', lambda m: m.group(1) or m.group(2), path)


def names(leaf, disks, real=os.path.realpath):
    """every name the registry may use for this leg: its guid, its by-id / sdX / dm-N name, and 'scsi-<id>' of the sdX it is now"""
    res = {leaf['guid']}
    for path in (leaf['name'], leaf['was']):
        base = path.rsplit('/', 1)[-1]
        if base:
            res.add(base)
            res.add(re.sub(r'-part\d+$', '', base))
            res.add(re.sub(r'^(sd[a-z]+)\d+$', r'\1', base))
    # the kernel name of a dead leg may belong to another disk by now: only a leg that is in use is resolved to its device
    dev = devof(leaf['name'], real) if leaf['state'] in ('ONLINE', 'DEGRADED') else ''
    if dev in disks:
        res.add('scsi-' + disks[dev][0])
        res.add(dev)
    return res


def find(tree, diskname, disks, real=os.path.realpath):
    """(top, slot, leaf) of the one leg with that name: top = the mirror/raidz (or the single disk), slot = its child that holds the leg
    (the leg itself, or a replacing/spare group); None when no leg, or more than one, has the name"""
    diskname = str(diskname).rsplit('/', 1)[-1]
    hits = []
    for top in tree['tops']:
        for slot in (top['kids'] if top['group'] else [top]):
            for leaf in leaves(slot):
                if diskname in names(leaf, disks, real):
                    hits.append((top, slot, leaf))
    return hits[0] if len(hits) == 1 else None


def enough(top, without):
    """True when the vdev still has all its data on real healthy legs without the leg of that guid"""
    good = [s for s in top['kids'] if any(healthy(l) and l['guid'] != without for l in leaves(s))]
    if top['name'].startswith('mirror-'):
        return len(good) >= 1
    m = re.match(r'^raidz([123]?)-', top['name'])
    return bool(m) and len(good) >= len(top['kids']) - int(m.group(1) or 1)


def hostof(leaf, disks, known):
    """the host that serves the disk of this leg, '' when not known"""
    if leaf['guid'] in known:
        return known[leaf['guid']]
    text = leaf['name'] + ' ' + leaf['was']
    for sid, host in disks.values():
        if 'scsi-' + sid in text:
            return host
    m = re.search(r'LIO-ORG_sd[a-z]+-([^:_/\s]+)[:_]', text)
    return m.group(1) if m else ''


def remember(trees, disks, known, real=os.path.realpath):
    """known + {guid: host} of every leg that is there now (a replaced leg's guid is never used again)"""
    res = dict(known)
    for tree in trees:
        for top in tree['tops']:
            for leaf in leaves(top):
                dev = devof(leaf['name'], real) if healthy(leaf) else ''
                if dev in disks:
                    res[leaf['guid']] = disks[dev][1]
    return dict(list(res.items())[-500:])


def loadhosts():
    try:
        with open(HOSTS) as f:
            return dict(json.load(f))
    except Exception:
        return {}


def keephosts(pools):
    """called every round: keeps HOSTS up to date with the pools imported here"""
    known, disks = loadhosts(), lio()
    trees = [t for t in (live(p)[0] for p in pools) if t]
    new = remember(trees, disks, known)
    if new != known:
        with open(HOSTS + '.new', 'w') as f:
            json.dump(new, f)
        os.replace(HOSTS + '.new', HOSTS)


def busy(tree):
    if tree['state'] not in ('ONLINE', 'DEGRADED'):
        return 'the pool is ' + tree['state']
    if 'in progress' in tree['scan'] and 'scrub' not in tree['scan']:
        return 'the pool is resilvering'
    return ''


def maystub(tree, diskname, ready, disks, known, real=os.path.realpath):
    """(leaf, '') when the dead leg may be replaced by a dm stub, else (None, reason)"""
    why = busy(tree)
    if why:
        return None, why
    hit = find(tree, diskname, disks, real)
    if not hit:
        return None, 'no leg of the pool has this name now'
    top, slot, leaf = hit
    if any(isstub(l) for l in leaves(slot)):
        return None, 'its slot holds a dm stub already'
    if leaf['state'] not in DEAD:
        return None, 'the leg is ' + leaf['state']
    if slot is not leaf:
        return None, 'the leg is being replaced'
    if not top['group']:
        return None, 'single disk, no redundancy'
    if not enough(top, leaf['guid']):
        return None, 'no real healthy leg would be left'
    host = hostof(leaf, disks, known)
    if not host:
        return None, 'the node of the leg is not known'
    if not ready:
        return None, 'the list of ready nodes is not known'
    if host in ready:
        return None, 'its node ' + host + ' is ready: the disk may come back'
    return leaf, ''


def maydetach(tree, diskname, disks, real=os.path.realpath):
    """(leaf, '') when a dead or stub leg may be detached from its replacing group / mirror, else (None, reason)"""
    if tree['state'] not in ('ONLINE', 'DEGRADED'):
        return None, 'the pool is ' + tree['state']
    hit = find(tree, diskname, disks, real)
    if not hit:
        return None, 'no leg of the pool has this name now'
    top, slot, leaf = hit
    if not (leaf['state'] in DEAD or (isstub(leaf) and leaf['state'] == 'OFFLINE')):
        return None, 'the leg is ' + leaf['state']
    if not top['group'] or (slot is leaf and not top['name'].startswith('mirror-')):
        return None, 'not in a mirror or a replacing group'
    if not enough(top, leaf['guid']):
        return None, 'no real healthy leg would be left'
    return leaf, ''


def toreplace(tree, diskname, disks, real=os.path.realpath):
    """(leaf, reason): the leg that a new real disk should replace when the optimiser asked for `diskname`; None = do nothing.  A dead
    leg or a stub of the same vdev goes first: the healthy legs of a degraded vdev are not touched"""
    why = busy(tree)
    if why:
        return None, why
    hit = find(tree, diskname, disks, real)
    if not hit:
        return None, 'no leg of the pool has this name now'
    top, slot, leaf = hit
    if slot is not leaf:
        return None, 'the leg is being replaced'
    if not healthy(leaf):
        return leaf, ''
    bad = [s for s in top['kids'] if not s['group'] and not healthy(s)]
    if bad:
        return bad[0], 'healthy leg of a degraded vdev kept, ' + bad[0]['name'] + ' is replaced instead'
    if any(s['group'] for s in top['kids']):
        return None, 'a leg of this vdev is being replaced'
    return leaf, ''


# QSD5.340 (QC test 677 step 5): a pool imported while a node was away lists that node's legs by the path ZFS saw last, often its
# node-local '/dev/sdX1' ("was /dev/sdk1").  When the node returns its disks come back here under OTHER sdX names (over iSCSI),
# and that sdX may be a leg of another pool: ZFS opens the recorded path, finds a foreign label and keeps the leg UNAVAIL for ever.
# The returned disk is not free either (its label names a member of the imported pool), and QSD5.336 does not stub a leg whose
# node is not known.  So the leg is found again by its ZFS label (pool guid + vdev guid), never by the path, and re-attached.

def imported():
    """{name: pool guid} of the pools imported here, None when zpool gave no answer"""
    rc, out, err = run([ZPOOL, 'list', '-H', '-o', 'name,guid'])
    if rc != 0:
        return None
    return dict(w for w in (l.split() for l in out.split('\n')) if len(w) == 2 and w[1].isdigit())


def inuse(trees, disks, real=os.path.realpath):
    """sdX of the cluster disks that a leg (not dead) of a pool imported here holds now, by its path or its scsi id"""
    res = set()
    for tree in trees:
        for top in tree['tops']:
            for leaf in leaves(top):
                if leaf['state'] in DEAD:
                    continue
                dev = devof(leaf['name'], real)
                if dev:
                    res.add(dev)
                res.update(sd for sd, (sid, host) in disks.items() if sid in leaf['name'])
    return res


def labels(disks, skip=(), read=None):
    """{'sdX': label} of the cluster disks seen here that no leg holds (label 0, one small read; None = no valid ZFS label)"""
    if read is None:
        from zfslabels import readlabel
        read = lambda sd: readlabel(sd, quick=True)
    return dict((sd, read(sd)) for sd in sorted(disks) if sd not in skip)


def mayreattach(tree, pguid, diskname, disks, readlabels, used, real=os.path.realpath):
    """({'leaf','dev','id','host','how'}, '') when the dead leg's own disk is back here: exactly one disk that no leg holds carries
    the label of this pool (pool guid) and of this leg (vdev guid).  how = 'online' when the leg's recorded path leads to that disk,
    'replace' when it leads elsewhere (the leg is then replaced by its own disk, named by its by-id name).  (None, reason) else."""
    why = busy(tree)
    if why:
        return None, why
    if not str(pguid).isdigit():
        return None, 'the pool guid is not known'
    hit = find(tree, diskname, disks, real)
    if not hit:
        return None, 'no leg of the pool has this name now'
    top, slot, leaf = hit
    if isstub(leaf):
        return None, 'the leg is a dm stub'
    if leaf['state'] not in DEAD:
        return None, 'the leg is ' + leaf['state']
    if slot is not leaf:
        return None, 'the leg is being replaced'
    if not top['group']:
        return None, 'single disk, no redundancy'
    if not enough(top, leaf['guid']):
        return None, 'no real healthy leg would be left'
    labs = readlabels() if callable(readlabels) else readlabels
    own = sorted(sd for sd, lab in labs.items() if lab and sd in disks and str(lab.get('pool_guid')) == str(pguid)
                 and str(lab.get('guid')) == leaf['guid'])
    if not own:
        return None, 'no disk here carries the label of the leg'
    if len(own) > 1:
        return None, 'the label of the leg is on %d disks: %s' % (len(own), ','.join(own))
    dev = own[0]
    if dev in used:
        return None, 'its disk ' + dev + ' is held by a leg of an imported pool'
    recorded = [p for p in (leaf['name'], leaf['was']) if devof(p, real) == dev]
    return {'leaf': leaf, 'dev': dev, 'id': disks[dev][0], 'host': disks[dev][1],
            'how': 'online' if recorded else 'replace', 'path': wholename(recorded[0]) if recorded else ''}, ''


def zerostub(mkdm='/pace/mkdm.sh'):
    """'dm-N' of a dm 'zero' device that no pool lists (made when there is none), '' when there is none for certain"""
    used = ''
    for args in ([ZPOOL, 'status', '-P'], [ZPOOL, 'import']):
        rc, out, err = run(args, 90)
        if rc != 0 and 'no pools' not in out + err:
            return ''
        used += out
    used = set(re.findall(r'dm-\d+', used))

    def iszero(dm):
        rc, out, err = run(['dmsetup', 'table', '/dev/' + dm])
        return rc == 0 and len(out.strip().split('\n')) == 1 and out.split()[2:3] == ['zero']
    for dm in sorted(set(re.findall(r'dm-\d+', run(['/pace/lstdm.sh'])[1]))):
        if dm not in used and iszero(dm):
            return dm
    for i in range(8):        # the kernel gives the lowest free dm-N, which may be the name of a stub (gone since a restart) in a pool
        m = re.search(r'result_(dm-\d+)result_', run([mkdm])[1])
        if m and m.group(1) not in used and iszero(m.group(1)):
            return m.group(1)
    return ''


if __name__ == '__main__':
    # poollegs.py <pool> [ready host ...]: dry run, changes nothing: what would be done with every leg of the pool
    import sys
    tree, why = live(sys.argv[1])
    print(sys.argv[1], why or tree['state'] + ' ' + tree['scan'])
    disks, known = lio(), loadhosts()
    for top in (tree['tops'] if tree else []):
        for leaf in leaves(top):
            ok, why = maystub(tree, leaf['guid'], sys.argv[2:], disks, known)
            print(top['name'], leaf['guid'], leaf['name'], leaf['state'], 'host=' + (hostof(leaf, disks, known) or '?'), 'stub:', 'YES' if ok else 'no, ' + why)
            if leaf['state'] in DEAD:
                trees = [t for t in (live(p)[0] for p in (imported() or {})) if t]
                used = inuse(trees, disks)
                back, why = mayreattach(tree, (imported() or {}).get(sys.argv[1], ''), leaf['guid'], disks, lambda: labels(disks, used), used)
                print('   re-attach:', '%s by %s (%s, host %s)' % (back['how'], back['id'], back['dev'], back['host']) if back else 'no, ' + why)
