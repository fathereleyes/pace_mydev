#!/usr/bin/python3
# QSD5.325 (QC test 656 step 5): a disk that no IMPORTED pool lists is not automatically free.  During a take over the pools of the
# lost node are imported nowhere for a while (and a stopped node exports its pools): their legs on the survivor were reported
# 'free' by putzpool.py, and selectspare.py 'zpool replace -f'-ed one of them into another degraded pool; '-f' overrides ZFS's own
# "is part of exported pool" refusal, so that pool was destroyed.  These helpers read the ZFS label on the disk and say whether the
# disk belongs to a pool that the cluster knows (ActPool/, poolnxt/, pools/ in etcd) or that 'zpool import' lists, and whether a
# pool of the cluster is waiting to be imported (spare selection waits for that import).
import os, subprocess, json, struct, hashlib, mmap
from time import time as stamp

LOG = '/root/foreigndisks.log'
STATE = '/root/foreigndisks.state'
HOLDSTATE = '/root/sparehold.state'
SCANSTATE = '/root/importscan.%s.state'
SCANQUIET = 600      # seconds without any change (disks, their state, missing pools) before the 'zpool import' scans are spaced out
SCANEVERY = 60       # and then one scan in so many seconds
HOLDMAX = 600        # seconds a pending import holds the spare selection at most (a pool that can never be imported must not stop it for ever)


def _run(args, t=30):
    try:
        r = subprocess.run(['timeout', str(t)] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return r.returncode, r.stdout.decode('utf-8', 'replace'), r.stderr.decode('utf-8', 'replace')
    except Exception as e:
        return 1, '', str(e)


def devpaths(disk):
    """candidate block devices (partition first) of a disk given as 'scsi-<id>', '/dev/disk/by-id/...', 'sdX' or '/dev/sdX'"""
    d = str(disk)
    if d.startswith('/dev/'):
        base = d
    elif d.startswith('scsi-') or d.startswith('wwn-') or d.startswith('ata-'):
        base = '/dev/disk/by-id/' + d
    else:
        base = '/dev/' + d
    if base.startswith('/dev/disk/by-id/'):
        return [base + '-part1', base]
    return [base + '1', base]


LINKWAIT = 60           # seconds between two udev requests for the same disk


def partlink(disk, real=os.path.realpath, trigger=None, now=None):
    """'' when /dev/disk/by-id/<disk>-part1 is a partition of the disk itself (or there is none), else why the disk must not be used.
    QSD5.344: after a restart of a node its LUNs can show other disks than before under the same sdX here.  udev renews the link of
    the disk, not the one of its partition, so scsi-<A>-part1 led to disk B: the label of B was read as the label of A, and ZFS, which
    opens a disk given by its by-id name through this link, would have written to B.  udev is asked to look at the disk and its
    partitions again (at most once in LINKWAIT seconds per disk); while the link stays wrong the disk is not used."""
    part = devpaths(disk)[0]
    if not part.startswith('/dev/disk/by-id/'):
        return ''

    def crossed():
        d, p = real(part[:-len('-part1')]), real(part)
        return (d, p) if d.startswith('/dev/sd') and p.startswith('/dev/sd') and p.rstrip('0123456789') != d else None
    bad = crossed()
    if not bad:
        return ''
    now = stamp() if now is None else now
    mark = '/run/partlink-' + os.path.basename(part)
    try:
        wait = 0 <= now - os.path.getmtime(mark) < LINKWAIT
    except OSError:
        wait = False
    if not wait:
        try:
            with open(mark, 'w'):
                pass
        except OSError:
            pass
        names = [os.path.basename(x) for d in bad for x in (d.rstrip('0123456789'), d.rstrip('0123456789') + '[0-9]*')]
        (trigger or (lambda n: _run(['/usr/bin/udevadm', 'trigger', '--action=change', '--subsystem-match=block', '--settle'] + ['--sysname-match=' + x for x in n], 20)))(names)
        after = crossed()
        try:
            with open(LOG, 'a') as f:
                f.write('%d partition link of %s led to %s, the disk is %s: udev asked, %s\n' % (now, os.path.basename(part), bad[1], bad[0], 'still wrong' if after else 'right now'))
        except OSError:
            pass
        if not after:
            return ''
    return 'its partition link leads to another disk (' + bad[1] + ', the disk is ' + bad[0] + ')'


def hastable(dev):
    """True when the disk carries a GPT partition table (512 or 4096 byte sectors); False also when it cannot be read"""
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_DIRECT)
        with os.fdopen(fd, 'rb', buffering=0) as f:
            buf = mmap.mmap(-1, 8192)
            return f.readinto(buf) == 8192 and b'EFI PART' in (buf[512:520], buf[4096:4104])
    except Exception:
        return False


def unreadtable(disk, real=os.path.realpath, parts=None, table=hastable, reread=None, now=None, seq=None):
    """'' when the kernel knows the partitions of the disk, else why the disk must not be used.
    QSD5.344: after a start of a node two disks of the other node had no sdX1: the kernel had not read their partition tables when the
    LUNs came up.  ZFS keeps its label in the partition, so no label was found and a leg of a healthy pool was reported as free.
    The table is read again (once per disk; after a failure at most once in LINKWAIT seconds)."""
    dev = real(devpaths(disk)[1])
    name = os.path.basename(dev)
    if not dev.startswith('/dev/sd') or not name.isalpha():
        return ''
    if (parts or (lambda n: [x for x in os.listdir('/sys/class/block/' + n) if x.startswith(n)] if os.path.isdir('/sys/class/block/' + n) else ['?']))(name):
        return ''
    if not table(dev):
        return ''
    now = stamp() if now is None else now
    if seq is None:
        try:
            with open('/sys/class/block/' + name + '/diskseq') as f:
                seq = f.read().strip()
        except OSError:
            seq = '?'
    mark, why = '/run/parttable-' + name, 'its partition table has not been read by the kernel'
    try:
        with open(mark) as f:
            old = f.read().split()
        if old[0] == seq and old[1] == 'ok':
            return ''                       # read again before: a table without any partition
        if old[0] == seq and 0 <= now - float(old[2]) < LINKWAIT:
            return why
    except (OSError, IndexError, ValueError):
        pass
    rc = (reread or (lambda d: _run(['/usr/sbin/blockdev', '--rereadpt', d], 20)[0]))(dev)
    if rc == 0 and reread is None:
        _run(['/usr/bin/udevadm', 'settle', '--timeout=5'], 10)
    try:
        with open(mark, 'w') as f:
            f.write('%s %s %d' % (seq, 'ok' if rc == 0 else 'bad', now))
        with open(LOG, 'a') as f:
            f.write('%d partition table of %s (%s) was not known to the kernel: read again, rc %s\n' % (now, name, os.path.basename(str(disk)), rc))
    except OSError:
        pass
    return '' if rc == 0 else why


LABELREAD = 131072      # first half of label 0: 16 KB of padding and boot header, then the 112 KB of the label's name/value list
NVOFF = 16384
MAGIC = 0x0210da7ab10c7a11


def parselabel(buf):
    """the name/value list of label 0 as {'name','pool_guid','guid','state','txg'} (strings), None unless it is complete and its
    SHA-256 (the one ZFS itself checks) is right.  None means 'ask blkid and zdb', never 'no label'."""
    try:
        if len(buf) < LABELREAD:
            return None
        phys = bytes(buf[NVOFF:LABELREAD])
        e = '<' if phys[-40:-32] == struct.pack('<Q', MAGIC) else '>'
        if struct.unpack(e + 'Q', phys[-40:-32])[0] != MAGIC:
            return None
        digest = hashlib.sha256(phys[:-32] + struct.pack(e + '4Q', NVOFF, 0, 0, 0)).digest()
        if struct.unpack('>4Q', digest) != struct.unpack(e + '4Q', phys[-32:]):
            return None
        if phys[0] != 1:        # 1 = XDR
            return None
        lab, pos = {}, 12
        while True:
            size = struct.unpack('>i', phys[pos:pos + 4])[0]
            if size == 0:
                break
            if size < 20 or pos + size > len(phys) - 40:
                return None
            n = struct.unpack('>i', phys[pos + 8:pos + 12])[0]
            key = phys[pos + 12:pos + 12 + n].decode('utf-8')
            at = pos + 12 + (n + 3) // 4 * 4
            kind, count = struct.unpack('>2i', phys[at:at + 8])
            if key in ('name', 'pool_guid', 'guid', 'state', 'txg') and count == 1:
                if kind == 8:
                    lab[key] = str(struct.unpack('>Q', phys[at + 8:at + 16])[0])
                elif kind == 9:
                    n = struct.unpack('>i', phys[at + 8:at + 12])[0]
                    lab[key] = phys[at + 12:at + 12 + n].decode('utf-8')
            pos += size
        return lab if all(lab.get(k) for k in ('name', 'pool_guid', 'guid', 'state', 'txg')) else None
    except Exception:
        return None


def quicklabel(dev):
    """label 0 of the device with ONE read of 128 KB past the page cache (no read-ahead), None when it is not readable or not valid"""
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_DIRECT)
        with os.fdopen(fd, 'rb', buffering=0) as f:
            buf = mmap.mmap(-1, LABELREAD)      # page aligned, as O_DIRECT wants it
            if f.readinto(buf) != LABELREAD:
                return None
        return parselabel(buf)
    except Exception:
        return None


def readlabel(disk, quick=False):
    """{'name','pool_guid','guid','state','txg','dev'} of the ZFS label on the disk, None when it carries no ZFS label.
    blkid -p (no cache) gives name and guids; state and txg are read later by fillstate() (zdb -l) when needed.
    quick=True (the registry loops, QSD5.337): label 0 is read from the disk by one small read, every time (nothing is cached);
    blkid and zdb are asked only when it is not valid.  zdb -l reads 5.5 MB per disk, on every run of every loop.  The check right
    before a disk is used (selectspare.py) does not set it."""
    unreadtable(disk)
    partlink(disk)
    for dev in devpaths(disk):
        if not os.path.exists(dev):
            continue
        lab = quicklabel(dev) if quick else None
        if lab:
            lab['dev'] = dev
            return lab
        rc, out, err = _run(['/usr/sbin/blkid', '-p', '-o', 'export', dev], 20)
        kv = dict(l.split('=', 1) for l in out.split('\n') if '=' in l)
        if kv.get('TYPE') != 'zfs_member':
            continue
        return {'name': kv.get('LABEL', ''), 'pool_guid': kv.get('UUID', ''), 'guid': kv.get('UUID_SUB', ''), 'state': None, 'txg': '', 'dev': dev}
    return None


def fillstate(lab):
    """state (0 active, 1 exported, 2 destroyed) and txg of the label, read with zdb -l only when needed"""
    if lab.get('state') is not None:
        return lab
    lab['state'] = ''
    rc, out, err = _run(['/usr/sbin/zdb', '-l', lab['dev']], 30)
    seen = set()
    for line in out.split('\n'):
        w = line.strip().split(':', 1)
        if len(w) == 2 and w[0] in ('state', 'txg') and w[0] not in seen:
            lab[w[0]] = w[1].strip()
            seen.add(w[0])
    return lab


class Ctx:
    """per run cache of the cluster's pool knowledge (etcd and zpool readings are done once, when first needed)"""
    def __init__(self, etcdip):
        self.etcdip = etcdip
        self._known = None
        self._imported = None
        self._members = {}
        self._scan = None
        self.etcdfail = False

    def known(self):
        """names of the pools this cluster knows: ActPool/, poolnxt/, pools/ keys"""
        if self._known is None:
            self._known = {}
            try:
                from etcdgetpy import etcdget as get
                for pfx in ('ActPool/', 'poolnxt/', 'pools/'):
                    rows = get(self.etcdip, pfx, '--prefix')
                    if 'not reachable' in str(rows):
                        self.etcdfail = True
                    for row in rows:
                        if isinstance(row, (list, tuple)) and len(row) > 1 and str(row[0]).startswith(pfx):
                            self._known.setdefault(str(row[0])[len(pfx):], {})[pfx[:-1]] = str(row[1])
            except Exception:
                self.etcdfail = True
        return self._known

    def imported(self):
        """{name: guid} of the pools imported on this node (this kernel)"""
        if self._imported is None:
            self._imported = {}
            rc, out, err = _run(['/sbin/zpool', 'list', '-H', '-o', 'name,guid'], 30)
            for line in out.split('\n'):
                w = line.split()
                if len(w) == 2:
                    self._imported[w[0]] = w[1]
        return self._imported

    def members(self, pool):
        """vdev guids of an imported pool ('zpool status -g')"""
        if pool not in self._members:
            rc, out, err = _run(['/sbin/zpool', 'status', '-g', pool], 30)
            self._members[pool] = set(w for line in out.split('\n') for w in line.split()[:1] if w.isdigit())
        return self._members[pool]

    def scan(self):
        """[(name, id, state)] of 'zpool import' (pools this node could import); None when the scan failed"""
        if self._scan is None:
            rc, out, err = _run(['/sbin/zpool', 'import'], 90)
            if rc != 0 and out.strip() == '' and 'no pools available' not in err:
                return None
            secs = []
            for line in out.split('\n'):
                w = line.split()
                if len(w) >= 2 and w[0] == 'pool:':
                    secs.append([w[1], '', ''])
                elif len(w) >= 2 and w[0] == 'id:' and secs:
                    secs[-1][1] = w[1]
                elif len(w) >= 2 and w[0] == 'state:' and secs:
                    secs[-1][2] = w[1]
            self._scan = [tuple(s) for s in secs]
        return self._scan


def staleleg(lab, ctx):
    """name of the pool imported here whose former leg the disk is (same pool guid, its vdev guid no longer in the pool: the leg of
    a node that was away, replaced by a dm stub meanwhile); '' otherwise.  Such a disk may heal ITS pool only."""
    if not lab:
        return ''
    name, pguid = lab.get('name', ''), lab.get('pool_guid', '')
    imp = ctx.imported()
    if name in imp and imp[name] == pguid and lab.get('guid') not in ctx.members(name):
        return name
    return ''


def foreignreason(disk, ctx, lab='unread', target=None):
    """'' when the disk may be used as a free disk (for pool `target` when given), else why not.  Free: no ZFS label, a label of a
    DESTROYED pool, or a stale former leg of a pool imported here (same pool guid, its vdev guid no longer in the pool) - for that
    pool only when `target` is given.  Not free: a member of a pool imported here, a label of a pool the cluster knows (etcd), or a
    label of a pool that 'zpool import' lists."""
    why = unreadtable(disk) or partlink(disk)
    if why:
        return why
    if lab == 'unread':
        lab = readlabel(disk)
    if not lab:
        return ''
    name, pguid = lab.get('name', ''), lab.get('pool_guid', '')
    imp = ctx.imported()
    if name in imp and imp[name] == pguid:
        if lab.get('guid') in ctx.members(name):
            return 'member of imported pool ' + name
        if target is not None and target != name:
            return 'former leg of pool ' + name + ' (kept to heal that pool, not ' + str(target) + ')'
        return ''
    if str(fillstate(lab).get('state', '')) == '2':
        return ''
    if name in ctx.known() or ctx.etcdfail:
        if ctx.etcdfail:
            return 'label of pool ' + name + ' and etcd gave no answer'
        return 'label of cluster pool ' + name + ' (pool guid ' + pguid + ', txg ' + str(lab.get('txg', '')) + ')'
    sc = ctx.scan()
    if sc is None:
        return 'label of pool ' + name + ' and zpool import gave no answer'
    if any(pguid == pid for pn, pid, st in sc):
        return 'label of importable pool ' + name + ' (pool guid ' + pguid + ')'
    return ''


def lognew(found):
    """found = {disk: reason}; a line in /root/foreigndisks.log for every disk whose reason is new or changed (logged once)"""
    try:
        with open(STATE) as f:
            old = json.load(f)
    except Exception:
        old = {}
    if old == found:
        return
    try:
        with open(LOG, 'a') as f:
            for d, why in found.items():
                if old.get(d) != why:
                    f.write('%d not free: %s %s\n' % (stamp(), d, why))
            for d in old:
                if d not in found:
                    f.write('%d no longer refused: %s (in a pool here now, gone, or free)\n' % (stamp(), d))
        with open(STATE, 'w') as f:
            json.dump(found, f)
    except Exception:
        pass


def diskprint():
    """every SCSI disk of this node with its identity, size and state (running, blocked, transport-offline, ...), from sysfs"""
    out = []
    base = '/sys/class/scsi_disk'
    for d in sorted(os.listdir(base)):
        row = [d]
        for f in ('device/wwid', 'device/state'):
            try:
                with open(os.path.join(base, d, f)) as h:
                    row.append(h.read().strip())
            except OSError:
                row.append('-')
        try:
            for blk in sorted(os.listdir(os.path.join(base, d, 'device/block'))):
                with open('/sys/class/block/' + blk + '/size') as h:
                    row.append(blk + ' ' + h.read().strip())
        except OSError:
            pass
        out.append(row)
    return out


class ScanGate:
    """says whether a 'zpool import' scan may be left out (QSD5.337: the loops read every disk for it every few seconds, for ever
    when a pool is gone for good).  A scan is left out only when for SCANQUIET seconds nothing changed (the disks, their state, the
    pools that are known but not imported, the boot) and the last scan found nothing to import; even then one runs every SCANEVERY
    seconds.  Any change, a scan that found something, a scan without an answer, or a missing or broken state file = scan now."""
    def __init__(self, user, missing, disks=None):
        self.path = SCANSTATE % user
        try:
            with open('/proc/sys/kernel/random/boot_id') as f:
                boot = f.read().strip()
            self.key = hashlib.sha256(json.dumps([boot, sorted(missing), (disks or diskprint)()]).encode()).hexdigest()
        except Exception:
            self.key = ''

    def _state(self):
        try:
            with open(self.path) as f:
                s = json.load(f)
            return {'key': str(s['key']), 'since': float(s['since']), 'last': float(s['last'])}
        except Exception:
            return None

    def skip(self, now=None):
        now = stamp() if now is None else now
        s = self._state()
        if not s or not self.key or s['key'] != self.key:
            return False
        return now - s['since'] >= SCANQUIET and 0 <= now - s['last'] < SCANEVERY

    def done(self, found, now=None):
        """after a scan; found = it listed something to import, or gave no answer (then the quiet time starts again)"""
        now = stamp() if now is None else now
        s = self._state()
        since = s['since'] if s and s['key'] == self.key and not found and s['since'] <= now else now
        tmp = '%s.%d' % (self.path, os.getpid())
        try:
            with open(tmp, 'w') as f:
                json.dump({'key': self.key, 'since': since, 'last': now}, f)
            os.replace(tmp, self.path)
        except Exception:
            pass


def pendingimports(ctx, importedpools):
    """(pending, waiting): waiting = the pools the cluster knows (ActPool/ or poolnxt/) that no node reports as imported;
    pending = {pool: reason} of those that 'zpool import' here lists with a state that can be imported (ONLINE/DEGRADED): a take
    over (or a stop) is in progress.  importedpools = names of the pools that a node which is up reports (hosts/<host>/current)."""
    out = {}
    names = [p for p, v in ctx.known().items() if ('ActPool' in v or 'poolnxt' in v) and p not in importedpools and 'pree' not in p]
    if not names:
        return out, names
    seen, now = holdseen(), stamp()
    if all(p in seen and now - seen[p] >= HOLDMAX for p in names):
        return out, names       # each of them has held the spares for its whole time: the scan cannot change the decision any more
    gate = ScanGate('spare', names)
    if gate.skip():
        return out, names       # nothing changed since the last scans, which found none of them importable
    sc = ctx.scan()
    if sc is None:
        gate.done(True)
        return dict((p, 'zpool import gave no answer') for p in names), names
    for p in names:
        ids = [pid for pn, pid, st in sc if pn == p and st in ('ONLINE', 'DEGRADED')]
        if ids:
            out[p] = 'not imported on any node, importable here (id ' + ','.join(ids) + ', ActPool ' + ctx.known()[p].get('ActPool', '-') + ', poolnxt ' + ctx.known()[p].get('poolnxt', '-') + ')'
    gate.done(bool(out))
    return out, names


def holdseen():
    """{pool: time it was first seen pending}, {} when there is none or the file is broken"""
    try:
        with open(HOLDSTATE) as f:
            return dict((str(p), float(t)) for p, t in json.load(f).items())
    except Exception:
        return {}


def holdspares(pending, waiting):
    """True while a pending import should hold the spare selection; at most HOLDMAX seconds per pool.  The first time a pool was
    seen pending is kept in /root/sparehold.state while the pool stays waiting (known, imported nowhere) - 'zpool import' does not
    list every pool in every scan, so a pool that can never be imported must not restart its time - and dropped once it is
    imported (or no longer known)."""
    seen = holdseen()
    now = stamp()
    new = dict((p, seen[p]) for p in waiting if p in seen)
    for p in pending:
        new.setdefault(p, now)
    if new != seen:
        try:
            with open(HOLDSTATE + '.%d' % os.getpid(), 'w') as f:
                json.dump(new, f)
            os.replace(HOLDSTATE + '.%d' % os.getpid(), HOLDSTATE)
            with open(LOG, 'a') as f:
                for p in new:
                    if p not in seen:
                        f.write('%d spare selection held (at most %d s): %s %s\n' % (now, HOLDMAX, p, pending.get(p, '')))
                for p in seen:
                    if p not in new:
                        f.write('%d spare hold ended (imported or no longer known): %s\n' % (now, p))
        except Exception:
            pass
    return any(p in new and now - new[p] < HOLDMAX for p in pending)


if __name__ == '__main__':
    # zfslabels.py <etcdip> [disk ...]: dry run, prints the decision for every disk given (or every LIO disk)
    import sys
    ctx = Ctx(sys.argv[1])
    disks = sys.argv[2:]
    if not disks:
        rc, out, err = _run(['/bin/lsscsi', '-is'], 30)
        disks = ['scsi-' + l.split()[6] for l in out.split('\n') if 'LIO' in l and len(l.split()) > 6]
    for d in disks:
        lab = readlabel(d)
        print(d, (lab or {}).get('name', '-'), (lab or {}).get('pool_guid', '-'), (lab or {}).get('txg', '-'), '=>', foreignreason(d, ctx, lab) or 'FREE')
    print('pending imports (pools imported on THIS node only counted as imported):', pendingimports(ctx, list(ctx.imported().keys()))[0])
