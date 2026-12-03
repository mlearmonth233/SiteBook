"""Rack elevations: one page per cabinet, drawn with your stencils on your template.

Where things come from
  cabinet       the LLD's Physical Location (else the site book's Rack / Location columns, else the SNMP location)
  RU            the RU column (LLD or site book) when filled, else auto-stacked as a draft:
                  top down from RU40 (RU41-42 left for patch panels): routers, firewalls, core, distribution, WLCs,
                  consoles, then switch stacks in member order with a 1U cable manager under each stack;
                  UPS and PDUs from RU1 up
  details       hostname, PID, IP, PDU feeds and power from the LLD; serial, software and PID from the captures

Devices are glued to the rack rails (move the rack and they follow; drag one off to unglue it).
DIN-rail switches (Stratix, IE) are drawn beside the rack; cabinets with only DIN-rail switches go on
'OT panels' pages; devices with no cabinet are listed on a last page.
"""
from __future__ import annotations

import collections
import datetime as dt
import os
import re
from dataclasses import dataclass, field

from .naming import Naming
from .vsdx import Drawing, Stencil

ONE_U = 1.75 / 12             # the stencil's rack is drawn at 1:12, so 1U = 0.1458 in
RACK_U = 42
TOP_GAP = 2

KIND_ORDER = {'router': 0, 'firewall': 1, 'core': 2, 'distro': 3, 'wlc': 4, 'console': 5, 'server': 6, 'switch': 7,
              'other': 8, 'ups': 9, 'pdu': 10}
CODE_KIND = {'core': 'core', 'distro': 'distro', 'access': 'switch', 'server': 'server', 'router': 'router',
             'firewall': 'firewall', 'wlc': 'wlc'}       # hostname role codes (Settings) -> rack kinds
_DOM_RANK = {'IT': 0, 'OT': 1, '': 2}
KIND_LABEL = {'router': 'Router', 'firewall': 'Firewall', 'core': 'Core', 'distro': 'Distribution', 'wlc': 'Wireless controller',
              'console': 'Console / OOB', 'server': 'Server switch', 'switch': 'Switch', 'other': 'Other', 'ups': 'UPS', 'pdu': 'PDU',
              'din': 'DIN rail'}
# rack units by PID (default 1)
HEIGHT = [(r'^C9606R', 8), (r'^C9404R', 4), (r'^C9407R', 10), (r'^C9410R', 13), (r'^(C9800-80|CW9800H2|AIR-CT8540)', 2),
          (r'^ISR44[3-6]1', 2), (r'^C8300-2N', 2), (r'^ASR100[2-6]', 2), (r'^N9K-C9[35]08', 13), (r'^PA-(3[2-4]|5[2-4])', 2),
          (r'^(SRT|SMT|SMX|SURT)\d+.*3U', 3), (r'^(SRT|SMT|SMX)\d+', 2)]
# front-panel shapes in your stencils, by PID (first match wins); (name, top-shape id) for multi-shape masters
FRONT = [(r'^C9300[LX]?-48|^C9200L?-48|^WS-C3[68]50-48|^WS-C2960[XS]?-48', '9300-48'),
         (r'^C9300[LX]?-24S|^C9300-24S', '9300-24S'),
         (r'^C9300[LX]?-24|^C9200L?-24|^WS-C3[68]50-24|^WS-C2960[XS]?-24', '9300-24'),
         (r'^C9500-40X', '9500-40x'), (r'^C9500-(48Y4C|24Y4C|32C|32QC)', '9500 9k 48YC'),
         (r'^N9K-|^N3K-', 'Nexus Front'), (r'^(CW9800M|C9800-40|C9800-L|CW9800H1)', 'WLC9800'),
         (r'^AIR-CT5520', 'WLC 5520'), (r'^AIR-CT5508', '5508'), (r'^C9606R', '9606R'),
         (r'^MS\d{3}|^MS-', 'Meraki OOB'), (r'^AP79\d\d|^AP89\d\d', 'Vertical PDU')]
# DIN-rail / panel switches in your OT stencil, by PID
OT_SHAPES = [(r'^1783-BMS20CG', '1783-BMS20CGN'), (r'^1783-BMS10CG', '1783-BMS10CGA'), (r'^1783-BMS06T', '1783-BMS06TA'),
             (r'^1783-BMS12T4E2', '1783-BMS12T4E2CGL'), (r'^1783-CMS20', '1783-CMS20DN'), (r'^1783-CMS10', '1783-CMS10DN'),
             (r'^1783-MS10T', '1783-MS10T'), (r'^1783-MX0?8T', '1783-MX8T'), (r'^1783-MX0?8F', '1783-MX08F'),
             (r'^1783-MX16T', '1783-MX16T'), (r'^1783-MX0?6T', '17893-MX6T'), (r'^1783-MMS10', '1783-MMS10'),
             (r'^1783-MMX0?8S', '1783-MMX8S'), (r'^1783-MMX14T', '1783-MMX14T2S'), (r'^1783-HMS8T', '1783-HMS8T4CGN'),
             (r'^1783-HMS16T', '1783-HMS16TG4'), (r'^1783-LMS', '1783-LMS8'), (r'^IE-3400', 'IE-3400-8T2S'),
             (r'^IEM-3400', 'IEM-3400-8T'), (r'^IEM-3300', 'IEM-3300-14T2S'), (r'^IE-3[23]00', 'IE-3200-8T2S'),
             (r'(?i)hirschmann|^BRS', 'Hirschmann BRS40'), (r'(?i)n-?tron.*16', 'N-Tron 16X'), (r'(?i)n-?tron', 'N Tron 8Tx')]
CABLE_MGR = 'New Cable Mgmt.1u'
RACK_SHAPE = '42u Rack Empty'
BACKGROUND = 'Rack Elevation Background'
RACK_TEXT = 'Rack Text'


def _kind(role: str, pid: str) -> str:
    r, p = (role or '').lower(), (pid or '').upper()
    if re.match(r'^1783-(?!IMS)|^IE-(1|2|3)\d{3}|^IE-4000|^IEM-|^IE-\d{4}', p) or re.search(r'stratix|hirschmann|n-?tron|s2500', p, re.I):
        if not re.match(r'^IE-(4010|5000|9[13]\d\d)', p):
            return 'din'
    if 'pdu' in r or re.match(r'^AP[78]\d{3}', p):
        return 'pdu'
    if r.strip() == 'ups' or re.match(r'^(SRT|SMT|SMX|SURT)\d', p):
        return 'ups'
    if re.search(r'router|rtr|sd-?wan', r) or re.match(r'^(VEP|ISR|ASR|C8[0-9]{3}|C11\d\d|CISCO\d{4})', p):
        return 'router'
    if re.search(r'\bfwl\b|firewall', r) or re.match(r'^(FORTIGATE|FG-|FGT|PA-\d|ASA|FPR)', p):
        return 'firewall'
    if re.search(r'\bwlc\b|wireless controller', r) or re.match(r'^(CW9800|C9800|AIR-CT)', p):
        return 'wlc'
    if re.search(r'console|avocent|\boob\b|out-of-band', r) or re.match(r'^(ACS\d|ACS-|OPENGEAR|IM72|CM81)', p):
        return 'console'
    if 'core' in r:
        return 'core'
    if 'distro' in r or 'distribution' in r:
        return 'distro'
    if 'server' in r:
        return 'server'
    if re.search(r'switch|access', r) or re.match(r'^(C9[2-6]\d\d|WS-C|N9K|N[35]K|C1000|IE-|MS\d|CBS)', p):
        return 'switch'
    return 'other'


def _height(pid: str) -> int:
    for pat, h in HEIGHT:
        if re.match(pat, pid or '', re.I):
            return h
    return 1


def _clean_pid(pid: str) -> str:
    """'C9300-48U' from LLD or capture text ('cisco C9300-48U', 'Cisco IOS Software ... S5200 ...')"""
    p = re.sub(r'^cisco\s+', '', (pid or '').strip(), flags=re.I)
    m = re.match(r'^([A-Z0-9][A-Za-z0-9./+-]{2,40})', p)
    if ' ' in p and not re.match(r'^[A-Z0-9-]+$', p.split()[0]):
        return p[:40]
    return m.group(1) if m else p[:40]


@dataclass
class Unit:
    host: str
    pid: str
    role: str = ''
    kind: str = 'other'
    ip: str = ''
    pdu_a: str = ''
    pdu_b: str = ''
    pdu_c: str = ''
    watts: int = 0
    project: str = ''
    serial: str = ''
    version: str = ''
    captured: bool = False
    cap_pid: str = ''
    base: str = ''
    member: int = 1
    ru: int | None = None          # lowest RU the device sits in
    ru_from: str = ''              # 'LLD' | 'site book' | 'auto'
    height: int = 1
    order: int = 0
    note: str = ''
    domain: str = ''               # IT / OT from the hostname

    @property
    def label(self) -> str:
        return '%s  %s%s' % (self.host, self.pid, ('  ' + self.ip) if self.ip else '')


@dataclass
class Cabinet:
    name: str
    area: str = ''
    units: list = field(default_factory=list)
    din: list = field(default_factory=list)
    overflow: list = field(default_factory=list)
    cable_mgrs: list = field(default_factory=list)     # RUs
    notes: list = field(default_factory=list)


def _ru(v) -> int | None:
    m = re.search(r'\d+', str(v or ''))
    return int(m.group(0)) if m and 0 < int(m.group(0)) <= 60 else None


def plan(lld: dict | None, cap: dict | None, settings: dict | None = None) -> dict:
    """the cabinets with their devices placed: {'cabinets': [...], 'panels': [...], 'unplaced': [...], 'stats': {...}}"""
    naming = Naming(settings)
    cap = cap or {}
    capl = {k.lower(): v for k, v in cap.items()}
    rows = []
    if lld and lld.get('equipment'):
        for i, e in enumerate(lld['equipment']):
            rows.append(dict(e, order=i, source='LLD'))
        in_lld = {e['host'].lower() for e in lld['equipment']}
        extra = [h for h in cap if h.lower() not in in_lld]
    else:
        extra = list(cap)
    for j, h in enumerate(extra):
        c = cap[h]
        loc = str(c.get('Rack') or '').strip() or str(c.get('Site Provided Location (To be used in ALL documentation going forward)') or '').strip() \
            or (str(c.get('Location') or '').strip()) or ('' if lld else str(c.get('SNMP String') or '').strip())
        rows.append({'host': h, 'pid': c.get('PID', ''), 'role': c.get('Zone', '') + ' switch' if c.get('Zone') else '',
                     'location': loc, 'area': '', 'ip': c.get('IP', ''), 'pdu_a': '', 'pdu_b': '', 'pdu_c': '', 'watts': 0,
                     'project': '', 'ru': '', 'order': 100000 + j, 'source': 'capture', 'new_pid': ''})
    units, where = [], {}
    names = {r['host'].lower() for r in rows}
    for r in rows:
        c = capl.get(r['host'].lower(), {})
        pid = _clean_pid(r.get('new_pid') or r.get('pid') or c.get('PID', ''))
        cap_pid = _clean_pid(c.get('PID', '')) if c else ''
        u = Unit(host=r['host'], pid=pid or cap_pid, role=r.get('role', ''), ip=r.get('ip') or (c.get('IP', '') if c else ''),
                 pdu_a=r.get('pdu_a', ''), pdu_b=r.get('pdu_b', ''), pdu_c=r.get('pdu_c', ''), watts=r.get('watts') or 0,
                 project=r.get('project', ''), serial=str(c.get('SN', '') or ''), version=str(c.get('SW Version', '') or ''),
                 captured=bool(c), cap_pid=cap_pid, order=r['order'])
        u.kind = _kind(u.role, u.pid)
        u.height = _height(u.pid)
        m = re.match(r'^(.+)-(\d{1,2})$', u.host)
        if m and m.group(1).lower() in names:
            u.base, u.member = m.group(1), int(m.group(2))
        else:
            u.base = u.host
        code = naming.role(u.base)                       # the role code in the hostname wins (a DIN-rail box stays DIN-rail)
        if code and u.kind not in ('din', 'pdu', 'ups'):
            u.kind = CODE_KIND.get(code, u.kind)
        u.domain = naming.domain(u.base)
        ru = _ru(r.get('ru'))
        if ru:
            u.ru, u.ru_from = ru, 'LLD'
        elif c and _ru(c.get('RU')):
            u.ru, u.ru_from = _ru(c.get('RU')), 'site book'
        if cap_pid and u.pid and cap_pid.upper() != u.pid.upper() and r.get('source') == 'LLD':
            u.note = 'capture says %s' % cap_pid
        units.append(u)
        where[u.host] = (r.get('location') or '', r.get('area', ''))
    cabs = collections.OrderedDict()
    unplaced = []
    for u in units:
        loc, area = where[u.host]
        if not loc:
            unplaced.append(u)
            continue
        cab = cabs.setdefault(loc.lower(), Cabinet(loc, area))
        (cab.din if u.kind == 'din' else cab.units).append(u)
    racks, panels = [], []
    for cab in cabs.values():
        if cab.units:
            _stack(cab)
            racks.append(cab)
        else:
            panels.append(cab)
    stats = {'racks': len(racks), 'panels': len(panels), 'unplaced': len(unplaced),
             'devices': sum(len(c.units) + len(c.din) for c in cabs.values()),
             'auto': sum(1 for c in racks for u in c.units if u.ru_from == 'auto'),
             'fixed': sum(1 for c in racks for u in c.units if u.ru_from in ('LLD', 'site book')),
             'overflow': sum(len(c.overflow) for c in racks)}
    return {'cabinets': racks, 'panels': panels, 'unplaced': unplaced, 'stats': stats}


def _stack(cab: Cabinet, rack_u: int = RACK_U, top_gap: int = TOP_GAP) -> None:
    used = {}

    def free(lo, h):
        return lo >= 1 and lo + h - 1 <= rack_u and all(r not in used for r in range(lo, lo + h))

    def take(u, lo):
        for r in range(lo, lo + u.height):
            used[r] = u.host
        u.ru = lo

    for u in cab.units:                                  # RUs someone filled in come first
        if u.ru:
            if free(u.ru, u.height):
                take(u, u.ru)
            else:
                cab.notes.append('%s: RU %d is taken or outside the rack - auto-placed instead.' % (u.host, u.ru))
                u.ru, u.ru_from = None, ''
    bottom = sorted((u for u in cab.units if not u.ru and u.kind in ('ups', 'pdu')), key=lambda u: (KIND_ORDER[u.kind] * -1, u.order))
    lo = 1
    for u in sorted(bottom, key=lambda u: (0 if u.kind == 'ups' else 1, u.order)):
        while lo <= rack_u and not free(lo, u.height):
            lo += 1
        if free(lo, u.height):
            take(u, lo)
            u.ru_from = 'auto'
            lo += u.height
        else:
            cab.overflow.append(u)
    blocks = collections.OrderedDict()
    for u in sorted((u for u in cab.units if not u.ru and u.kind not in ('ups', 'pdu')),
                    key=lambda u: (KIND_ORDER[u.kind], _DOM_RANK.get(u.domain, 2), u.order)):     # IT before OT within a kind
        blocks.setdefault((KIND_ORDER[u.kind], _DOM_RANK.get(u.domain, 2), u.base.lower()), []).append(u)
    cur = rack_u - top_gap
    for _key, members in blocks.items():
        members.sort(key=lambda u: (u.member, u.order))
        for u in members:
            top = cur
            while top >= u.height and not free(top - u.height + 1, u.height):
                top -= 1
            if top >= u.height and free(top - u.height + 1, u.height):
                take(u, top - u.height + 1)
                u.ru_from = 'auto'
                cur = u.ru - 1
            else:
                cab.overflow.append(u)
        if members[0].kind in ('switch', 'server') and any(u.ru for u in members):
            low = min(u.ru for u in members if u.ru)
            if free(low - 1, 1) and low - 1 >= 1:
                used[low - 1] = '(cable manager)'
                cab.cable_mgrs.append(low - 1)
                cur = low - 2
    if cab.overflow:
        cab.notes.append("%d device(s) don't fit in %dU: %s" % (len(cab.overflow), rack_u, ', '.join(u.host for u in cab.overflow)))


# ------------------------------------------------------------------------------------------------------- drawing
def _front(pid: str):
    for pat, name in FRONT:
        if re.search(pat, pid or '', re.I):
            return name
    return None


def _ot_shape(pid: str):
    for pat, name in OT_SHAPES:
        if re.search(pat, pid or ''):
            return name
    return None


class _Ctx:
    def __init__(self, d: Drawing, stencils: list):
        self.d, self.st = d, stencils
        self.cache = {}

    def master(self, name):
        key = name if isinstance(name, str) else name[0]
        if key not in self.cache:
            try:
                self.cache[key] = self.d.find_master(self.st, key)
            except Exception:
                self.cache[key] = None
        return self.cache[key]


def draw(result: dict, template: str, stencil_paths: list, path: str, site: str, address: str = '',
         source: str = '', captured: str = '', progress=None) -> dict:
    """write the rack elevations to path; returns counts for the run page"""
    stencils = [Stencil(p) for p in stencil_paths]
    d = Drawing(template, keep_pages=False)
    cx = _Ctx(d, stencils)
    missing = set()
    for need in (RACK_SHAPE, BACKGROUND):
        if cx.master(need) is None:
            missing.add(need)
    if RACK_SHAPE in missing:
        raise ValueError("Your stencils have no '%s' shape - add the stencil that has it in Settings." % RACK_SHAPE)
    today = dt.date.today()
    cabs, panels, unplaced = result['cabinets'], result['panels'], result['unplaced']
    total_pages = len(cabs) + (len(panels) + 11) // 12 + (1 if unplaced else 0)
    page_no = 0
    for i, cab in enumerate(cabs):
        page_no += 1
        if progress:
            progress('Rack elevations: %s' % cab.name, i / max(1, len(cabs) + 1))
        pg = d.add_page(cab.name, 17, 11, user={'ShowU': True})
        _frame(pg, cx, pg.name, site, address, today, page_no, total_pages)
        _rack_page(pg, cx, cab, source, captured, missing)
    for k in range(0, len(panels), 12):
        page_no += 1
        pg = d.add_page('OT panels %d' % (k // 12 + 1) if len(panels) > 12 else 'OT panels', 17, 11)
        _frame(pg, cx, pg.name, site, address, today, page_no, total_pages)
        _panel_page(pg, cx, panels[k:k + 12], missing)
    if unplaced:
        page_no += 1
        pg = d.add_page('Not placed', 17, 11)
        _frame(pg, cx, pg.name, site, address, today, page_no, total_pages)
        _unplaced_page(pg, unplaced, source)
    if not page_no:                                      # a drawing needs a page: say why it's empty
        page_no = 1
        pg = d.add_page('Rack elevations', 17, 11)
        _frame(pg, cx, pg.name, site, address, today, 1, 1)
        pg.text(8.5, 6.0, 14, 1.0, 'No devices with a cabinet to draw. Add the low-level design (its Physical Location column), '
                'or fill the Rack / Location columns in the site book.', size=0.16, align=1)
    d.save(path)
    st = dict(result['stats'])
    st['pages'] = page_no
    st['missing_shapes'] = sorted(missing)
    return st


def _frame(pg, cx, name, site, address, today, n, total):
    bg = cx.master(BACKGROUND)
    if bg is None:
        pg.box(8.5, 10.5, 16.5, 0.5, '%s Layout' % name, fill=None, line='#1B2330', size=0.17, bold=True)
        pg.text(8.5, 0.55, 16, 0.3, 'Rack Elevations: %s   %s   Page %d of %d' % (site, address, n, total), size=0.11, align=1)
        return
    sub = {'11': {'text': 'Rack Elevations Diagrams: %s' % site}, '16': {'text': address or ' '},
           '18': {'text': 'Created: %s' % today.strftime('%Y, %B %-d')}, '13': {'fields': {0: today.strftime('%Y/%m/%d')}},
           '12': {'fields': {0: str(n), 1: str(total)}}, '20': {'fields': {0: name}}, '21': {'fields': {0: name}}}
    m = cx.d.masters[bg]
    sub = {k: v for k, v in sub.items() if k in m.by_id}
    pg.drop(bg, 8.5, 5.5, sub=sub)


def _rails(pg, rack_id, conn_sid, ru):
    return (rack_id, conn_sid, 2 * (ru - 1)), (rack_id, conn_sid, 2 * (ru - 1) + 1)


def _props(u: Unit, cab: Cabinet) -> dict:
    p = collections.OrderedDict()
    p['Hostname'] = u.host
    p['ProductNumber'] = u.pid
    for k, v in (('Role', u.role), ('IT / OT', u.domain), ('IP', u.ip), ('Serial', u.serial), ('Software', u.version), ('PDU A', u.pdu_a),
                 ('PDU B', u.pdu_b), ('PDU C', u.pdu_c), ('Power (W)', u.watts or ''), ('Project', u.project),
                 ('Cabinet', cab.name), ('RU', u.ru or ''), ('RU from', {'auto': 'auto-stacked draft'}.get(u.ru_from, u.ru_from)),
                 ('Captured', 'Yes' if u.captured else 'No')):
        if v not in ('', None):
            p[k] = v
    return p


def _rack_page(pg, cx, cab: Cabinet, source, captured, missing):
    d = cx.d
    rack_mid = cx.master(RACK_SHAPE)
    rm = d.masters[rack_mid]
    conn = next((s for s in rm.by_id.values() if len(s.conns) >= 2 * RACK_U), None)
    RX, RY = 3.3, 5.75
    rack = pg.drop(rack_mid, RX, RY, props={'Cabinet': cab.name})
    pg.text(4.8, 9.85, 9.0, 0.3, 'DRAFT - check RU positions on site.  %s' % (
        'Devices auto-stacked from RU40 down (routers, firewalls, core, WLC, then switch stacks with a cable manager under each); '
        'PDUs from RU1 up.' if any(u.ru_from == 'auto' for u in cab.units) else 'RU positions from %s.' % (
            ', '.join(sorted({u.ru_from for u in cab.units if u.ru_from})) or 'the LLD')), size=0.1, color='#C00000', align=0)
    lab_w = 2.45
    cm = cx.master(CABLE_MGR)
    by_ru = sorted((u for u in cab.units if u.ru), key=lambda u: -u.ru)
    if conn is None:
        missing.add('rack connection points')
        return
    lx_left, _ = pg.point(rack, conn.id, 0)
    lx_right, _ = pg.point(rack, conn.id, 1)
    rail_w = lx_right - lx_left
    for u in by_ru:
        front = _front(u.pid)
        mid = cx.master(front) if front else None
        part = front[1] if isinstance(front, tuple) else None
        label = {'text': u.label + (('   (%s)' % u.note) if u.note else ''), 'width': lab_w, 'size': 0.09,
                 'color': '#1B2330' if u.captured or not cab else '#1B2330'}
        props = _props(u, cab)
        if mid is not None:
            m = d.masters[mid]
            top = m.top(part)
            if top.is1d:
                pg.drop(mid, 0, 0, part=part, glue=_rails(pg, rack, conn.id, u.ru), label=label, props=props, name=u.host)
                continue
            w, h = top.v('Width'), top.v('Height')
            span = u.height * ONE_U
            dx = rail_w / 2 - w / 2 + top.v('LocPinX')
            dy = (span - h) / 2 + top.v('LocPinY')
            f = pg.pin_formulas(rack, conn.id, 2 * (u.ru - 1), dx, dy)
            pg.drop(mid, f['PinX'][0], f['PinY'][0], part=part, cells=f, label=label, props=props, name=u.host)
            continue
        # no front panel for this PID: a labelled box on the rails
        missing.add(u.pid or '(no PID)')
        span = u.height * ONE_U
        f = pg.pin_formulas(rack, conn.id, 2 * (u.ru - 1), rail_w / 2, span / 2)
        fill = {'pdu': '#2B2B2B', 'ups': '#3B4A5A', 'firewall': '#8A2A1E', 'router': '#22406A'}.get(u.kind, '#4A5566')
        pg.box(f['PinX'][0], f['PinY'][0], rail_w - 0.02, span - 0.012, u.pid or u.kind.upper(), fill=fill, line='#1B2330',
               size=min(0.085, span * 0.6), color='#FFFFFF', formulas={'PinX': f['PinX'][1], 'PinY': f['PinY'][1]}, props=props, name=u.host)
        g = pg.pin_formulas(rack, conn.id, 2 * (u.ru - 1) + 1, 0.06 + lab_w / 2, span / 2)
        pg.text(g['PinX'][0], g['PinY'][0], lab_w, max(span, 0.12), label['text'], size=0.0833,
                formulas={'PinX': g['PinX'][1], 'PinY': g['PinY'][1]})
    for ru in cab.cable_mgrs:
        if cm is not None and d.masters[cm].top().is1d:
            pg.drop(cm, 0, 0, glue=_rails(pg, rack, conn.id, ru), name='Cable manager')
        else:
            f = pg.pin_formulas(rack, conn.id, 2 * (ru - 1), rail_w / 2, ONE_U / 2)
            pg.box(f['PinX'][0], f['PinY'][0], rail_w - 0.02, ONE_U - 0.012, 'Cable manager', fill='#1B1B1B', color='#FFE066',
                   size=0.08, formulas={'PinX': f['PinX'][1], 'PinY': f['PinY'][1]})
    # stack brackets and summaries
    bx = lx_right + 0.06 + lab_w + 0.12
    blocks = collections.OrderedDict()
    for u in by_ru:
        blocks.setdefault(u.base.lower(), []).append(u)
    for base, mem in blocks.items():
        if len(mem) < 2 and mem[0].kind not in ('switch', 'server'):
            continue
        hi = max(u.ru + u.height - 1 for u in mem)
        lo = min(u.ru for u in mem)
        _, ytop = pg.point(rack, conn.id, 2 * hi)
        _, ybot = pg.point(rack, conn.id, 2 * (lo - 1))
        pg.line(bx, ytop - 0.01, bx, ybot + 0.01, color='#1B2330', weight=0.012)
        pg.line(bx - 0.06, ytop - 0.01, bx, ytop - 0.01, color='#1B2330', weight=0.012)
        pg.line(bx - 0.06, ybot + 0.01, bx, ybot + 0.01, color='#1B2330', weight=0.012)
        counts = collections.Counter(u.pid for u in mem)
        first = min(mem, key=lambda u: u.member)
        title = '%s%s' % (KIND_LABEL.get(first.kind, 'Switch'), ' stack' if len(mem) > 1 else '')
        lines = [title, first.base] + ['%d x %s' % (n, p) for p, n in counts.items()]
        if first.ip:
            lines.append(first.ip)
        hgt = max(ytop - ybot, 0.16 * len(lines))
        pg.text(bx + 0.12 + 1.2, (ytop + ybot) / 2, 2.4, hgt, '\n'.join(lines), size=0.0903, align=0)
    # rack name and PDU note under the rack
    rt = cx.master(RACK_TEXT)
    if rt is not None:
        top = d.masters[rt].top()
        pg.drop(rt, RX, 2.02, fields={0: pg.name} if top.fields else None, text=None if top.fields else pg.name)
    else:
        pg.text(RX, 2.02, 3.0, 0.3, pg.name, size=0.14, bold=True, align=1)
    pdus = [u for u in cab.units if u.kind == 'pdu']
    if pdus:
        pids = collections.Counter(u.pid for u in pdus)
        pg.text(RX, 1.62, 3.6, 0.36, '%s\n%s' % (', '.join('%d x %s PDU%s' % (n, p, 's' if n > 1 else '') for p, n in pids.items()),
                                                   ', '.join(u.host for u in pdus)), size=0.09, align=1)
    _info(pg, cab, source, captured)
    if cab.din:
        _din_row(pg, cx, cab.din, 10.0, 4.6, 6.4, 'DIN rail / not rack-mounted in %s' % cab.name, missing)


def _info(pg, cab: Cabinet, source, captured):
    units = cab.units + cab.din
    kinds = collections.Counter(KIND_LABEL.get(u.kind, u.kind) for u in units)
    watts = sum(u.watts or 0 for u in units)
    feeds = collections.Counter()
    for u in units:
        for p in (u.pdu_a, u.pdu_b, u.pdu_c):
            if p:
                feeds[p] += 1
    not_cap = [u.host for u in units if not u.captured]
    lines = ['Cabinet: %s' % cab.name]
    if cab.area and cab.area.lower() != cab.name.lower():
        lines.append('LLD section: %s' % cab.area)
    lines.append('Devices: %d  (%s)' % (len(units), ', '.join('%d %s' % (n, k) for k, n in kinds.most_common())))
    doms = collections.Counter(u.domain for u in units if u.domain)
    if doms:
        lines.append('IT / OT: %s' % ', '.join('%d %s' % (doms[k], k) for k in ('IT', 'OT') if doms.get(k))
                     + ('' if sum(doms.values()) == len(units) else ', %d other' % (len(units) - sum(doms.values()))))
    if watts:
        lines.append('Power supplies: %s W in total (from the LLD)' % format(watts, ','))
    if feeds:
        lines.append('PDU feeds: %s' % ', '.join('%s x%d' % (p, n) for p, n in sorted(feeds.items())))
    lines.append('Captured: %d of %d%s' % (len(units) - len(not_cap), len(units), (' (%s)' % captured) if captured else ''))
    if not_cap:
        lines.append('Not captured: %s' % ', '.join(not_cap[:10]) + (' ...' if len(not_cap) > 10 else ''))
    mism = [u for u in units if u.note]
    for u in mism[:4]:
        lines.append('Check %s: LLD says %s, %s' % (u.host, u.pid, u.note))
    lines += cab.notes[:4]
    if source:
        lines.append('Source: %s' % source)
    h = 0.165 * len(lines) + 0.22
    pg.box(13.25, 9.8 - h / 2, 6.3, h, '\n'.join(lines), fill='#F4F6F9', line='#9AA6B5', size=0.11, align=0, valign=0, margin=0.1)


def _din_row(pg, cx, units, x0, ytop, width, title, missing, max_h=1.5, limit=10, min_w=1.2, gap=0.12):
    if title:
        pg.text(x0 + width / 2, ytop, width, 0.25, title, size=0.11, bold=True, align=0)
        ytop -= 0.3
    x, y = x0, ytop
    rowh = 0
    for u in units[:limit]:
        name = _ot_shape(u.pid)
        mid = cx.master(name) if name else None
        size = None
        if mid is not None:
            m = cx.d.masters[mid]
            top = m.top()
            ex = m.extent()
            w, h = ex[2] - ex[0], ex[3] - ex[1]
            if h > max_h and not top.is1d:              # big pictures are scaled down to fit
                s = max_h / h
                size = (top.v('Width') * s, top.v('Height') * s)
                ex = tuple(v * s for v in ex)
                w, h = w * s, h * s
        else:
            w, h = 0.6, 0.9
        cell_w = max(w, min_w)
        if x + cell_w > x0 + width + 0.01:
            x, y = x0, y - rowh - 0.5
            rowh = 0
        if mid is not None:
            pg.drop(mid, x + cell_w / 2 - (ex[0] + ex[2]) / 2, y - h / 2 - (ex[1] + ex[3]) / 2, size=size,
                    props={'Hostname': u.host, 'IP': u.ip, 'Serial': u.serial}, name=u.host)
        else:
            missing.add(u.pid or '(no PID)')
            pg.box(x + cell_w / 2, y - h / 2, w, h, u.pid, fill='#E8EEF6', line='#4A5566', size=0.08)
        pg.text(x + cell_w / 2, y - h - 0.2, cell_w + 0.1, 0.36, '%s\n%s%s' % (u.host, u.pid, ('  ' + u.ip) if u.ip else ''), size=0.075, align=1)
        x += cell_w + gap
        rowh = max(rowh, h)
    if len(units) > limit:
        pg.text(x0 + width / 2, y - rowh - 0.55, width, 0.2, '... and %d more' % (len(units) - limit), size=0.08, align=0)


def _panel_page(pg, cx, panels, missing):
    cw, ch = 3.95, 2.85
    for i, cab in enumerate(panels):
        col, row = i % 4, i // 4
        x0 = 0.55 + col * (cw + 0.12)
        ytop = 9.95 - row * (ch + 0.12)
        pg.box(x0 + cw / 2, ytop - ch / 2, cw, ch, '', fill=None, line='#9AA6B5', rounding=0.05)
        pg.text(x0 + cw / 2, ytop - 0.18, cw - 0.2, 0.25, cab.name + ('   (LLD: %s)' % cab.area if cab.area and cab.area.lower() != cab.name.lower() else ''),
                size=0.11, bold=True, align=0)
        if len(cab.din) <= 3:
            _din_row(pg, cx, cab.din, x0 + 0.1, ytop - 0.4, cw - 0.2, '', missing, max_h=1.45, limit=3, min_w=1.1, gap=0.08)
        else:
            pg.text(x0 + cw / 2, ytop - ch / 2 - 0.1, cw - 0.25, ch - 0.6, '\n'.join(
                '%s  %s  %s' % (u.host, u.pid, u.ip) for u in cab.din[:14]), size=0.08, align=0, valign=0)


def _unplaced_page(pg, units, source):
    pg.text(8.5, 9.9, 15.8, 0.3, '%d device(s) with no cabinet%s - add a Physical Location to place them.' % (
        len(units), (' in %s' % source) if source else ''), size=0.12, bold=True, align=0)
    per_col = 46
    cols = [units[i:i + per_col] for i in range(0, min(len(units), per_col * 4), per_col)]
    for c, chunk in enumerate(cols):
        pg.text(0.6 + c * 4.0 + 1.95, 9.55 - 0.08 * per_col, 3.95, 0.16 * per_col,
                '\n'.join('%s  %s%s' % (u.host, u.pid, ('  ' + u.ip) if u.ip else '') for u in chunk), size=0.08, align=0, valign=0)
    if len(units) > per_col * 4:
        pg.text(8.5, 1.3, 15.8, 0.25, '... and %d more (see the LLD).' % (len(units) - per_col * 4), size=0.1, align=0)
