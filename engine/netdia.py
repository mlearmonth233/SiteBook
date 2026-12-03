"""Fill your network diagram template (Core, Distro and Server Switches pages) from the captures and the LLD.

The template's shapes carry NEET-style shape data (_VisDM_Hostname, _VisDM_Physical_Location, _VisDM_IP,
_VisDM_Unit_1..7, _VisDM_Primary/Secondary_Local/Remote/Type ...) and slot names (NEET_Slot: C.CORE.A, D.ROW.01 ...).
This sets that shape data, so every field that shows it updates, writes port names into the port labels, and
removes the slots a site doesn't use.

Who goes where
  roles     the role code in the hostname (Settings; default SWC core, SWD distribution, SWA access, SWS server,
            RTR router, FWL firewall, WLC), else the LLD Role column, else the model, else the topology
            (a switch with six or more switch neighbours counts as distribution)
  IT / OT   from the hostname (Settings; default P0 after the site code is IT, O0 is OT)
  Core      the IT core: core A/B (the two chassis of a StackWise Virtual pair, or two cores), IT routers, WLCs,
            IT distribution chassis and the firewalls, with the links between them from CDP/LLDP
  OT Core   the same for the OT core, on a page made from the template's 'OT Core Page 4 Distros' shape
  Distro    one page per distribution switch (or pair), IT first, then OT, then others: rails A/B and up to 14
            access stacks per page with both uplinks (local = distribution port, remote = access port) and the
            AP models behind each stack
  Server    server switches (IT first) with their uplinks to the switches above them
"""
from __future__ import annotations

import collections
import datetime as dt
import re

from .naming import Naming
from .vsdx import Drawing, TemplatePage, _template_pages, copy_page, instance_page, open_page

ROLE_TEXT = [('core', r'\bcore\b'), ('distro', r'distro|distribution'), ('router', r'router|\brtr\b|sd-?wan'),
             ('wlc', r'\bwlc\b|wireless controller'), ('firewall', r'\bfwl\b|firewall'), ('server', r'server'),
             ('access', r'access|switch')]
_AP = re.compile(r'^(cisco\s+)?(AIR-|C91\d\d|CW91\d\d|C9\d{3}AX|MR\d)', re.I)
DISTRO_MIN_NEIGHBOURS = 6
OT_CORE_SHAPE = 'OT Core Page 4 Distros'
_DOM_RANK = {'IT': 0, 'OT': 1, '': 2}


def _member(host: str, names: set):
    m = re.match(r'^(.+)-(\d{1,2})$', host or '')
    if m and m.group(1).lower() in names:
        return m.group(1), int(m.group(2))
    return host, 1


def _switch_no(port: str) -> int:
    """the stack member / SVL chassis a port is on: Te2/0/1 -> 2, Gi1/1 -> 1"""
    m = re.match(r'^[A-Za-z-]+(\d+)/\d+(?:/\d+)?$', port or '')
    return int(m.group(1)) if m and '/' in port and port.count('/') >= 2 else 1


class Site:
    """logical devices (a stack or StackWise Virtual pair is one device with members), roles, IT/OT and links"""

    def __init__(self, T: dict | None, lld: dict | None, cap: dict | None, devices=None, settings: dict | None = None):
        self.T, self.lld, self.cap = T or {}, lld or {}, cap or {}
        self.naming = Naming(settings)
        rows = list(self.lld.get('equipment') or [])
        names = {r['host'].lower() for r in rows} | {h.lower() for h in self.cap}
        self.dev = collections.OrderedDict()            # logical host -> info
        for r in rows:
            base, n = _member(r['host'], names)
            d = self._dev(base)
            d['members'][n] = {'host': r['host'], 'pid': r.get('pid', ''), 'location': r.get('location', ''), 'ip': r.get('ip', '')}
            if n == 1:
                d['role_text'] = r.get('role', '') or d['role_text']
                d['ip'] = d['ip'] or r.get('ip', '')
                d['location'] = r.get('location', '') or d['location']
        for h, c in self.cap.items():
            base, n = _member(h, names)
            d = self._dev(base)
            m = d['members'].setdefault(n, {'host': h, 'pid': '', 'location': '', 'ip': ''})
            m['pid'] = str(c.get('PID') or '') or m['pid']
            m['serial'] = str(c.get('SN') or '')
            m['location'] = m['location'] or str(c.get('Rack') or c.get('Location') or '')
            d['captured'] = True
            if n == 1:
                d['ip'] = d['ip'] or str(c.get('IP') or '')
                d['location'] = d['location'] or m['location']
        if 'Devices' in self.T:
            col = {c: i for i, c in enumerate(self.T['Devices'].columns)}
            for r in self.T['Devices'].rows:
                d = self._dev(r[col['Hostname']])
                d['captured'] = True
                d['ip'] = d['ip'] or (r[col['Mgmt IP']] or '')
                d['model'] = r[col['Model']] or ''
        self.links = collections.defaultdict(list)       # (a, b) -> [(port on a, port on b, mode on a, po on a, allowed VLANs)]
        if 'Links' in self.T:
            lc = {c: i for i, c in enumerate(self.T['Links'].columns)}
            for r in self.T['Links'].rows:
                a, b = r[lc['Device A']], r[lc['Device B']]
                if not a or not b or a == b:
                    continue
                pa, pb, ma, mb = r[lc['Port A']] or '', r[lc['Port B']] or '', r[lc['Mode A']] or '', r[lc['Mode B']] or ''
                poa, pob = r[lc['Po A']] or '', r[lc['Po B']] or ''
                va = str(r[lc['Allowed A']] or '') if 'Allowed A' in lc else ''
                vb = str(r[lc['Allowed B']] or '') if 'Allowed B' in lc else ''
                self.links[(a, b)].append((pa, pb, ma or mb, poa, va or vb))
                self.links[(b, a)].append((pb, pa, mb or ma, pob, vb or va))
        if 'Neighbours' in self.T:
            nc = {c: i for i, c in enumerate(self.T['Neighbours'].columns)}
            for r in self.T['Neighbours'].rows:
                a, b = r[nc['Hostname']], re.split(r'\.', r[nc['Neighbour']] or '')[0]
                pa, pb = r[nc['Local port']] or '', r[nc['Neighbour port']] or ''
                caps = r[nc['Capabilities']] or ''
                if not a or not b or a == b or _AP.match(re.sub(r'^cisco\s+', '', r[nc['Platform']] or '', flags=re.I)):
                    continue
                if b not in self.dev and not (re.search(r'Switch|Router', caps) and not re.search(r'Phone|Host', caps)):
                    continue                             # phones, PCs, cameras ... are not links between network devices
                if not any(l[0] == pa for l in self.links.get((a, b), [])):
                    self.links[(a, b)].append((pa, pb, '', '', ''))
                    if not any(l[0] == pb for l in self.links.get((b, a), [])):
                        self.links[(b, a)].append((pb, pa, '', '', ''))
        self.nbrs = collections.defaultdict(set)
        for a, b in self.links:
            self.nbrs[a].add(b)
        self.aps = collections.defaultdict(collections.Counter)    # switch -> AP model counts
        if devices:
            from .wlc import ap_inventory, is_wlc
            for dv in devices:
                if is_wlc(dv):
                    for ap in ap_inventory(dv):
                        if ap.get('cdp_switch'):
                            self.aps[ap['cdp_switch']][ap.get('model') or 'AP'] += 1
        if not self.aps and 'Neighbours' in self.T:
            nc = {c: i for i, c in enumerate(self.T['Neighbours'].columns)}
            for r in self.T['Neighbours'].rows:
                plat = re.sub(r'^cisco\s+', '', r[nc['Platform']] or '', flags=re.I)
                if _AP.match(plat):
                    self.aps[r[nc['Hostname']]][plat] += 1
        for h, d in self.dev.items():
            d['domain'] = self.naming.domain(h)
            d['role'], d['role_from'] = self._role(h, d)
        self.named = any(d['domain'] for d in self.dev.values())   # the site follows the IT/OT naming

    def _dev(self, h):
        if h not in self.dev:
            self.dev[h] = {'host': h, 'members': {}, 'role_text': '', 'ip': '', 'location': '', 'captured': False, 'model': ''}
        return self.dev[h]

    def _role(self, h, d):
        """(role, where it came from)"""
        t = (d.get('role_text') or '').lower()
        pid = (d['members'].get(1, {}).get('pid') or d.get('model') or '').upper()
        code = self.naming.role(h)
        if code:
            return code, 'hostname'
        for role, pat in ROLE_TEXT[:-1]:                 # an explicit role in the LLD
            if re.search(pat, t):
                return role, 'LLD'
        if re.search(r'\bpdu\b|\bups\b|console|access point|\bap\b', t) or re.match(r'^(AP[78]\d{3}|AIR-|C91\d\d|CW91)', pid):
            return 'other', 'LLD'
        if re.match(r'^(CW9800|C9800|AIR-CT)', pid):
            return 'wlc', 'model'
        if re.match(r'^(ISR|ASR|C8[0-9]{3}|VEP)', pid):
            return 'router', 'model'
        if re.match(r'^(FORTIGATE|FG-|FGT|PA-|ASA|FPR)', pid):
            return 'firewall', 'model'
        # a generic 'switch': the ones many other switches hang off are distribution
        sw = [n for n in self.nbrs.get(h, ()) if not _AP.match(self.dev.get(n, {}).get('model', '') or '')]
        if len(sw) >= DISTRO_MIN_NEIGHBOURS:
            return 'distro', 'topology'
        return ('access' if (t or self.cap or self.T) else 'other'), 'default'

    # ---- queries
    def by_role(self, role, domain=None):
        """hosts with that role, IT first, then OT, then names that follow neither; domain keeps only IT or OT"""
        hs = [h for h, d in self.dev.items() if d['role'] == role and (domain is None or d['domain'] == domain)]
        return sorted(hs, key=lambda h: _DOM_RANK.get(self.dev[h]['domain'], 2))

    def links_between(self, a, b, b_member=None):
        """[(port on a, port on b, mode, po)]; b_member keeps only links that land on that chassis of b"""
        out = list(self.links.get((a, b), []))
        if b_member:
            out = [l for l in out if _switch_no(l[1]) == b_member]
        return out

    def block(self, h, member=None) -> dict:
        """the _VisDM shape data for a device block: one chassis (member=n) or the whole stack"""
        d = self.dev.get(h) or {'host': h, 'members': {}, 'ip': '', 'location': '', 'role': 'access'}
        mem = d['members']
        if member is not None and member in mem:
            m = mem[member]
            units = [m.get('pid', '')]
            host = m.get('host') or h
            loc = m.get('location') or d.get('location', '')
            ip = d.get('ip', '') if member == 1 else (m.get('ip') or d.get('ip', ''))
        else:
            units = [mem[k].get('pid', '') for k in sorted(mem)] or [d.get('model', '')]
            host, loc, ip = h, d.get('location', ''), d.get('ip', '')
        v = {'_VisDM_Hostname': host, '_VisDM_Physical_Location': loc or '', '_VisDM_IP': ip or '',
             '_VisDM_Unit_Count': str(max(1, len(units)))}
        for i in range(1, 8):
            v['_VisDM_Unit_%d' % i] = units[i - 1] if i <= len(units) else ''
        return v


# ------------------------------------------------------------------------------------------------------- pages
def _slots(master):
    return {s.props['NEET_Slot']: s for s in master.by_id.values() if s.props.get('NEET_Slot')}


def _expand(master, dele) -> list:
    """a group inside the page shape goes too when every slot in it is being removed (e.g. a Po label and its ellipse)"""
    dset = set(dele)
    changed = True
    while changed:
        changed = False
        for s in master.by_id.values():
            if s.id in dset or s.parent is None or not s.kids:
                continue
            inside = [x for x in s.walk() if x is not s and x.props.get('NEET_Slot')]
            if inside and all(x.id in dset or _under(x, dset, s) for x in inside):
                dset.add(s.id)
                changed = True
    return list(dset)


def _under(x, dset, stop):
    p = x.parent
    while p is not None and p is not stop:
        if p.id in dset:
            return True
        p = p.parent
    return False


def _vals(sid, block: dict) -> dict:
    return {(sid, k): v for k, v in block.items()}


def _type(mode: str) -> str:
    m = (mode or '').lower()
    return 'Trunk' if 'trunk' in m else ('Access' if m else '')


def fill(template: str, path: str, site: Site, title: str = '', progress=None) -> dict:
    d = Drawing(template, keep_pages=True)
    names = [n for n, _, _, _ in _template_pages(d)]
    info = {'pages': [], 'filled': collections.Counter(), 'notes': []}
    core_page = next((n for n in names if re.match(r'^core$', n, re.I)), next((n for n in names if 'core' in n.lower()), None))
    distro_page = next((n for n in names if re.match(r'^distro', n, re.I)), None)
    server_page = next((n for n in names if 'server' in n.lower()), None)
    if core_page:
        _core(d, open_page(d, core_page), site, title, info, 'IT' if site.named else None)
        # the OT core gets its own page, from the template's OT core page shape
        if site.named and site.by_role('core', 'OT'):
            if OT_CORE_SHAPE in d.by_name:
                tp = instance_page(d, d.by_name[OT_CORE_SHAPE], 'OT Core', core_page)
                _core(d, tp, site, title, info, 'OT')
            else:
                info['notes'].append("OT core %s: the template has no '%s' shape for an OT core page." % (
                    ', '.join(site.by_role('core', 'OT')), OT_CORE_SHAPE))
    if distro_page:
        _distros(d, distro_page, site, info)
    if server_page:
        _servers(d, open_page(d, server_page), site, info)
    if not (core_page or distro_page or server_page):
        info['notes'].append("The template has no Core, Distro or Server Switches page, so nothing was filled.")
    for tp in d.tpages:
        el, m = _main_instance(tp)
        if el is None or not _slots(m):
            info['notes'].append('%s: no slot shapes (NEET_Slot) on this page, so it was left as it is.' % tp.name)
    guessed = [h for h, x in site.dev.items() if x['role'] == 'distro' and x['role_from'] == 'topology']
    if guessed:
        info['notes'].append('%d switch(es) without a role code were taken as distribution because six or more switches '
                             'connect to them: %s.' % (len(guessed), ', '.join(guessed[:8]) + (' ...' if len(guessed) > 8 else '')))
    d.save(path)
    info['filled'] = dict(info['filled'])
    return info


def _main_instance(tp: TemplatePage):
    inst = tp.instances()
    if not inst:
        return None, None
    return max(inst, key=lambda x: len(x[1].by_id))


def _pair(site, hosts):
    """A/B chassis refs for the first of these: its two chassis (StackWise Virtual / HA), or the first two hosts"""
    if not hosts:
        return None, None
    h = hosts[0]
    if len(site.dev[h]['members']) >= 2:
        return (h, 1), (h, 2)
    return (h, None), ((hosts[1], None) if len(hosts) > 1 else None)


def _core(d, tp, site: Site, title, info, domain):
    """a Core page (C.* slots): domain 'IT' or 'OT' picks the core and its routers, WLCs and distribution;
    None when the site doesn't follow the IT/OT naming"""
    el, m = _main_instance(tp)
    if el is None:
        return
    slots = _slots(m)
    vals, texts, dele = {}, {}, []
    def pick(role):
        if domain is None:
            return site.by_role(role)
        if domain == 'IT':                              # IT, else names that follow neither convention - never OT
            return site.by_role(role, 'IT') or site.by_role(role, '')
        return site.by_role(role, 'OT')
    cores = pick('core')
    A, B = _pair(site, cores)

    def put(slot, ref):
        s = slots.get(slot)
        if s is None:
            return
        if ref is None:
            dele.append(s.id)
            return
        vals.update(_vals(s.id, site.block(ref[0], ref[1])))
        info['filled'][slot.split('.')[1]] += 1

    put('C.CORE.A', A)
    put('C.CORE.B', B)
    rtr = pick('router')
    wlc = pick('wlc')
    fws = site.by_role('firewall')                    # the IT/OT firewalls sit between both cores
    dist = pick('distro')
    ra, rb = ((rtr[0], None) if rtr else None), ((rtr[1], None) if len(rtr) > 1 else None)
    put('C.RTR.A', ra)
    put('C.RTR.B', rb)
    wa, wb = _pair(site, wlc)
    put('C.WLC.A', wa)
    put('C.WLC.B', wb)
    fa, fb = _pair(site, fws)
    put('C.FW.A', fa)
    put('C.FW.B', fb)
    for slot, f in (('C.FW.A', fa), ('C.FW.B', fb)):
        s_ = slots.get(slot)
        if s_ is None or f is None:
            continue
        for which, cref in (('Primary', A), ('Secondary', B)):
            ls = [l for l in site.links_between(f[0], cref[0]) if not cref[1] or _switch_no(l[1]) == cref[1]] if cref else []
            l = ls[0] if ls else None
            vals[(s_.id, '_VisDM_%s_Local' % which)] = l[0] if l else ''
            vals[(s_.id, '_VisDM_%s_Remote' % which)] = l[1] if l else ''
            vals[(s_.id, '_VisDM_%s_Type' % which)] = _type(l[2]) if l else ''
    # distribution: DIST.1/2 = the two chassis of the first distribution switch (or the first two), DIST.3/4 the next ...
    n_dist = len([k for k in slots if re.match(r'^C\.DIST\.\d+$', k)])
    dchas = []
    for h in dist:
        if len(site.dev[h]['members']) >= 2:
            dchas.append([(h, 1), (h, 2)])
        elif dchas and len(dchas[-1]) == 1 and dchas[-1][0][1] is None:
            dchas[-1].append((h, None))
        else:
            dchas.append([(h, None)])
    flat = [x for p in dchas[:n_dist // 2] for x in (p + [None])[:2]]
    flat += [None] * (n_dist - len(flat))
    for i, ref in enumerate(flat[:n_dist], 1):
        put('C.DIST.%d' % i, ref)
    if len(dchas) > n_dist // 2:
        info['notes'].append('%s: %d distribution switches - the page has room for %d; the rest are on the Distro pages.' % (
            tp.name, len(dchas), n_dist // 2))

    def label(slot, text):
        s = slots.get(slot)
        if s is not None:
            texts[s.id] = text

    def links(x, y):
        """links between chassis refs x and y (logical host, member or None)"""
        if x is None or y is None:
            return []
        out = []
        for l in site.links_between(x[0], y[0]):
            if x[1] and x[0] == y[0]:
                continue
            if x[1] and _switch_no(l[0]) != x[1]:
                continue
            if y[1] and _switch_no(l[1]) != y[1]:
                continue
            out.append(l)
        return out
    # router <-> core, router A <-> B, WLC <-> core, distribution <-> core
    for side, r in (('A', ra), ('B', rb)):
        core_ref = A if side == 'A' else B
        ls = links(r, core_ref) or links(r, (core_ref[0], None) if core_ref else None)
        for n in (1, 2):
            l = ls[n - 1] if len(ls) >= n else None
            label('C.R.%s.%d.RTR' % (side, n), l[0] if l else '')
            label('C.R.%s.%d.CORE' % (side, n), l[1] if l else '')
    ab = links(ra, rb)
    label('C.R.AB.1.A', ab[0][0] if ab else '')
    label('C.R.AB.1.B', ab[0][1] if ab else '')
    for side, w in (('A', wa), ('B', wb)):
        core_ref = A if side == 'A' else B
        ls = []
        if w and core_ref and not (side == 'B' and wa and w[0] == wa[0]):     # an HA standby's links aren't in CDP
            ls = [l for l in site.links_between(w[0], core_ref[0]) if not core_ref[1] or _switch_no(l[1]) == core_ref[1]]
            if not ls and side == 'A':
                ls = site.links_between(w[0], core_ref[0])
        for n in (1, 2, 3):
            l = ls[n - 1] if len(ls) >= n else None
            label('C.W.%s.%d.CORE' % (side, n), l[1] if l else '')
            label('C.W.%s.%d.WLC' % (side, n), l[0] if l else '')
    for g in range(1, n_dist // 2 + 1):
        pairref = flat[2 * (g - 1):2 * g]
        for di, dref in zip('AB', pairref):
            for ci, cref in zip('AB', (A, B)):
                ls = links(dref, cref)
                for n in (1, 2):
                    l = ls[n - 1] if len(ls) >= n else None
                    label('C.D%d.%s%s.%d.DIST' % (g, di, ci, n), l[0] if l else '')
                    label('C.D%d.%s%s.%d.CORE' % (g, di, ci, n), l[1] if l else '')
        pos = sorted({l[3] for dref in pairref for cref in (A, B) for l in links(dref, cref) if l[3]})
        label('C.D%d.PO' % g, ', '.join(pos) if pos else '')
        for n in range(1, 5):
            label('C.D%d.SVL.%d.A' % (g, n), '')
            label('C.D%d.SVL.%d.B' % (g, n), '')
    for n in range(1, 5):
        label('C.CORE.SVL.%d.A' % n, '')
        label('C.CORE.SVL.%d.B' % n, '')
    # the firewalls' uplinks: C.UPL.L* to core A, C.UPL.R* to core B (local = core port, remote = firewall port)
    for side, cref in (('L', A), ('R', B)):
        ups = sorted((k for k in slots if re.match(r'^C\.UPL\.%s\d+$' % side, k)), key=lambda k: int(re.sub(r'\D', '', k.split('.')[-1])))
        ls = [(l, f) for f in (fa, fb) if f and cref for l in links(cref, f)]
        for i, k in enumerate(ups):
            sid = slots[k].id
            l, f = ls[i] if i < len(ls) else (None, None)
            vals[(sid, '_VisDM_Host')] = (cref[0] if cref else '') if l else ''
            vals[(sid, '_VisDM_Remote_Host')] = f[0] if l else ''
            vals[(sid, '_VisDM_Local_Interface')] = l[0] if l else ''
            vals[(sid, '_VisDM_Remote_Interface')] = l[1] if l else ''
            vals[(sid, '_VisDM_Allowed_VLAN')] = (l[4] if len(l) > 4 else '') if l else ''
            vals[(sid, '_VisDM_VLAN')] = _type(l[2]) if l else ''
    # unused slots go with their device
    gone = {k for k, s in slots.items() if s.id in dele}
    for k, s in slots.items():
        g = re.match(r'^C\.D(\d+)\.', k)
        if g and 'C.DIST.%d' % (2 * int(g.group(1)) - 1) in gone and 'C.DIST.%d' % (2 * int(g.group(1))) in gone:
            dele.append(s.id)
        elif ('C.RTR.B' in gone and (k.startswith('C.R.B.') or k.startswith('C.R.AB.') or k.startswith('C.RL.B') or k.startswith('C.WAN.B'))) or \
             ('C.RTR.A' in gone and (k.startswith('C.R.A.') or k.startswith('C.R.AB.') or k.startswith('C.RL.A') or k.startswith('C.WAN.A'))) or \
             ('C.WLC.B' in gone and k.startswith('C.W.B.')) or ('C.WLC.A' in gone and k.startswith('C.W.A.')) or \
             ('C.CORE.B' in gone and k.startswith('C.CORE.SVL.')) or \
             ('C.FW.A' in gone and 'C.FW.B' in gone and k.startswith('C.UPL.')):
            dele.append(s.id)
    # small unlabelled marks (a Po ellipse on the SVL lines) inside a distribution block that's gone
    top = m.tops[0]
    for g in range(1, n_dist // 2 + 1):
        if not ('C.DIST.%d' % (2 * g - 1) in gone and 'C.DIST.%d' % (2 * g) in gone):
            continue
        sec = [k for k in top.kids if (k.props.get('NEET_Slot') or '').startswith('C.D%d.' % g)
               or k.props.get('NEET_Slot') in ('C.DIST.%d' % (2 * g - 1), 'C.DIST.%d' % (2 * g))]
        if not sec:
            continue
        x0, x1 = min(k.v('PinX') for k in sec) - 0.3, max(k.v('PinX') for k in sec) + 0.3
        y0, y1 = min(k.v('PinY') for k in sec) - 0.3, max(k.v('PinY') for k in sec) + 0.3
        for k in top.kids:
            if not k.props.get('NEET_Slot') and k.v('Width') < 1 and k.v('Height') < 1 and \
                    x0 <= k.v('PinX') <= x1 and y0 <= k.v('PinY') <= y1:
                dele.append(k.id)
    today = dt.date.today().isoformat()
    for slot, text in (('T.PROJECT', 'Project: %s' % title), ('T.VERSION', 'Version: draft (Site Book)'), ('T.DATE', 'Date: %s' % today)):
        label(slot, text)
    for k in list(texts):
        if k in dele:
            texts.pop(k)
    tp.fill(el, m, vals, texts={k: (v or ' ') for k, v in texts.items()}, delete=_expand(m, dele))
    info['pages'].append(tp.name)


def _distros(d, page_name, site: Site, info):
    dist = site.by_role('distro')
    groups = []
    used = set()
    for h in dist:
        if h in used:
            continue
        if len(site.dev[h]['members']) >= 2:
            groups.append(((h, 1), (h, 2)))
            used.add(h)
            continue
        # pair two distribution switches of the same kind (IT / OT) that serve the same access switches
        mate = None
        for o in dist:
            if o != h and o not in used and len(site.dev[o]['members']) < 2 and site.dev[o]['domain'] == site.dev[h]['domain']:
                if site.nbrs.get(h, set()) & site.nbrs.get(o, set()) or o in site.nbrs.get(h, set()):
                    mate = o
                    break
        groups.append(((h, None), (mate, None) if mate else None))
        used.add(h)
        if mate:
            used.add(mate)
    if not groups:
        info['notes'].append('Distro page: no distribution switches found (role code, LLD role or the topology).')
        return
    pages = []
    for ga, gb in groups:
        hosts = {ga[0]} | ({gb[0]} if gb else set())
        access = sorted({n for hh in hosts for n in site.nbrs.get(hh, ())
                         if n not in hosts and site.dev.get(n, {}).get('role', 'access') in ('access', 'server')})
        chunks = [access[i:i + 14] for i in range(0, len(access), 14)] or [[]]
        for rows in chunks:
            pages.append((ga, gb, rows))
    for i, (ga, gb, rows) in enumerate(pages):
        name = 'Distro %d' % (i + 1)
        tp = open_page(d, page_name) if i == 0 else copy_page(d, page_name, name)
        _distro_page(tp, site, ga, gb, rows, info)
        info['pages'].append(tp.name)


def _distro_page(tp, site: Site, ga, gb, rows, info):
    el, m = _main_instance(tp)
    if el is None:
        return
    slots = _slots(m)
    vals, dele = {}, []
    ra, rb = slots.get('D.RAIL.A'), slots.get('D.RAIL.B')
    if ra is not None:
        vals.update(_vals(ra.id, site.block(ga[0], ga[1])))
        vals[(ra.id, '_VisDM_Role')] = 'D'
    if rb is not None:
        if gb:
            vals.update(_vals(rb.id, site.block(gb[0], gb[1])))
            vals[(rb.id, '_VisDM_Role')] = 'D'
        else:
            dele.append(rb.id)
    for i in range(1, 15):
        row = slots.get('D.ROW.%02d' % i)
        ap = slots.get('D.AP.%02d' % i)
        if row is None:
            continue
        ap_block = ap.parent if ap is not None and ap.parent is not None and ap.parent.parent is not None else ap
        if i > len(rows):
            dele.append(row.id)
            if ap_block is not None:
                dele.append(ap_block.id)
            continue
        h = rows[i - 1]
        vals.update(_vals(row.id, site.block(h)))
        vals[(row.id, '_VisDM_Role')] = 'S' if site.dev.get(h, {}).get('role') == 'server' else 'A'
        for which, g in (('Primary', ga), ('Secondary', gb)):
            if g is None:
                for k in ('Local', 'Remote', 'Type'):
                    vals[(row.id, '_VisDM_%s_%s' % (which, k))] = ''
                continue
            ls = site.links_between(h, g[0], b_member=g[1] if g[1] else None)
            if not ls and g[1]:
                # ports that don't say which chassis they're on (Gi0/1): first link to A, second to B
                plain = [l for l in site.links_between(h, g[0]) if (l[1] or '').count('/') < 2]
                ls = plain[(0 if which == 'Primary' else 1):][:1]
            l = ls[0] if ls else None
            vals[(row.id, '_VisDM_%s_Host' % which)] = g[0]
            vals[(row.id, '_VisDM_%s_Local' % which)] = l[1] if l else ''      # distribution end
            vals[(row.id, '_VisDM_%s_Remote' % which)] = l[0] if l else ''     # access end
            vals[(row.id, '_VisDM_%s_Type' % which)] = _type(l[2]) if l else ''
        if gb is None:
            for s in row.walk():                         # the right-hand uplink goes with rail B
                if s.name.startswith('Uplink R 2 L'):
                    dele.append(s.id)
        aps = site.aps.get(h) or collections.Counter()
        vals[(row.id, '_VisDM__of_AP')] = str(sum(aps.values()))
        if ap is not None:
            txt = next((s for s in ap.walk() if '_VisDM_AP_Type_1' in s.props), None)
            if txt is not None:
                lines = ['%d x %s' % (n, mdl) for mdl, n in aps.most_common(6)]
                for k in range(1, 7):
                    vals[(txt.id, '_VisDM_AP_Type_%d' % k)] = lines[k - 1] if k <= len(lines) else ''
            if not aps:
                dele.append(ap_block.id)
        info['filled']['access'] += 1
    tp.fill(el, m, vals, delete=_expand(m, dele))


def _servers(d, tp, site: Site, info):
    el, m = _main_instance(tp)
    if el is None:
        return
    servers = site.by_role('server')
    vals, texts, dele = {}, {}, []
    tops = m.tops
    blocks = [s for s in tops if '_VisDM_Hostname' in s.props]
    rails = sorted([s for s in blocks if s.name.lower().startswith(('core', 'dist'))], key=lambda s: (-round(s.v('PinY'), 1), s.v('PinX')))
    boxes = sorted([s for s in blocks if s not in rails], key=lambda s: -s.v('PinY'))
    left_up = [s for s in tops if s.name.startswith('Uplink L 2 R')]
    right_rem = [s for s in tops if any(k == '_VisDM_Remote_Interface' for k in s.props) and not s.name.startswith('Uplink')]
    # which switches the server switches hang off (the most common neighbours that aren't servers)
    ups = collections.Counter(n for h in servers for n in site.nbrs.get(h, ()) if site.dev.get(n, {}).get('role') != 'server')
    up = [h for h, _ in ups.most_common(2)]
    if not up:
        core = site.by_role('core', 'IT') if site.named else site.by_role('core')
        up = (core or site.by_role('core'))[:1]
    if up and len(site.dev.get(up[0], {}).get('members', {})) >= 2:
        A, B = (up[0], 1), (up[0], 2)
    else:
        A = (up[0], None) if up else None
        B = (up[1], None) if len(up) > 1 else None
    sections = [rails[i:i + 2] for i in range(0, len(rails), 2)]
    per = max(1, len(boxes) // max(1, len(sections)))
    for si, sec in enumerate(sections):
        mine = boxes[si * per:(si + 1) * per]
        rows = servers[si * per:(si + 1) * per]
        if not rows:
            for s in sec + mine:
                dele.append(s.id)
            continue
        sec = sorted(sec, key=lambda s: s.v('PinX'))
        for s, ref in zip(sec, (A, B)):
            if ref:
                vals.update(_vals(s.id, site.block(ref[0], ref[1])))
            else:
                dele.append(s.id)
    for i, box in enumerate(boxes):
        y = box.v('PinY')
        near_l = min(left_up, key=lambda s: abs(s.v('PinY') - y), default=None)
        near_r = sorted(right_rem, key=lambda s: abs(s.v('PinY') - y))[:3]
        near_r = [s for s in near_r if abs(s.v('PinY') - y) < 0.45]
        if i >= len(servers):
            if box.id not in dele:
                dele.append(box.id)
            if near_l is not None and abs(near_l.v('PinY') - y) < 0.45:
                dele.append(near_l.id)
            dele.extend(s.id for s in near_r)
            continue
        h = servers[i]
        vals.update(_vals(box.id, site.block(h)))
        for g, shapes in ((A, [near_l] if near_l is not None and abs(near_l.v('PinY') - y) < 0.45 else []), (B, near_r)):
            ls = site.links_between(h, g[0], b_member=g[1]) if g else []
            l = ls[0] if ls else None
            for s in shapes:
                for part in s.walk():
                    if '_VisDM_Local_Interface' in part.props:
                        vals[(part.id, '_VisDM_Local_Interface')] = l[1] if l else ''
                    if '_VisDM_Remote_Interface' in part.props:
                        vals[(part.id, '_VisDM_Remote_Interface')] = l[0] if l else ''
                    if '_VisDM_TYPE' in part.props:
                        vals[(part.id, '_VisDM_TYPE')] = _type(l[2]) if l else ''
        info['filled']['server'] += 1
    if len(servers) > len(boxes):
        info['notes'].append('%s: %d server switches - the page has room for %d.' % (tp.name, len(servers), len(boxes)))
    for s in m.by_id.values():                           # placeholder labels with no data
        t = s.plain_text()
        if re.match(r'^(S\.P\.[\d.]+[AB]|Po\?)$', t):
            texts[s.id] = ''
    for k in list(texts):
        if k in dele:
            texts.pop(k)
    tp.fill(el, m, vals, texts={k: (v or ' ') for k, v in texts.items()}, delete=_expand(m, dele))
    info['pages'].append(tp.name)
