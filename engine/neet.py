"""The NEET-style site book: the same sheets, order, columns and layout as the WWT IT/OT Sitebook,
filled from the switch captures. Sheets that need other inputs (WLC, firewall, Versa, PDU files, UVEx,
PTP output) keep their headers with a note saying what they need.

Everything here is built from data already parsed by sitebook.build (the T tables), the capture
commands (via the cached ntc parser) and the few config facts engine.config reads.
"""
from __future__ import annotations

import collections
import datetime as dt
import ipaddress
import json
import math
import os
import re
from dataclasses import dataclass, field

from . import parsers as P
from .capture import canonical
from .config import is_private, network_of, parse_config
from . import wlc as W
from .precheck import ignored, DEFAULT_IGNORE

HERE = os.path.dirname(os.path.abspath(__file__))
LAYOUT = json.load(open(os.path.join(HERE, 'neet_layout.json')))
SPEC = {s['sheet']: s for s in LAYOUT['sheets']}
ORDER = [s['sheet'] for s in LAYOUT['sheets']]
EXTRA = ['Links', 'STP roots', 'STP blocked', 'STP ports', 'Site VLANs', 'PoE', 'CLI check']

DEFAULTS = {
    'mgmt_vlan': '3899',             # OT site-managed switches are expected to have their management SVI here
    'parking_vlan': '990',           # unused-port parking VLAN ("In 990")
    'it_host_pattern': r'^[A-Z]{5}P\d\d',   # IT standard hostnames (e.g. ABCDEP01SWA001); everything else is OT
    'ot_host_pattern': r'^[A-Z]{5}O\d\d',   # OT standard hostnames (e.g. ABCDEO01SWC001)
    'role_codes': 'SWC=core, SWD=distribution, SWA=access, SWS=server, RTR=router, FWL=firewall, WLC=wlc',   # role codes in hostnames (drawings)
    'too_many': 20,                  # SNMP Status: list the devices up to this many
    'unused_min_days': 28,           # Counter Unused: only count zero-counter ports once the switch has been up this long
    'ping_workers': 64,              # DNS sheet: lookups / pings at a time
    'ping_timeout_ms': 1000,         # DNS sheet: wait per ping
    'check_ignore': r'WAP|HOST\d|SRV|ESX',   # capture check: neighbour names never expected to have a capture
    'eol_pids': ['1783-MS06T', '1783-MS10T', '1783-MX08T', 'WS-C3850-24XS-S'],   # starting list; edit in Settings
}

try:
    import netaddr
    def oui(mac: str) -> str:
        try:
            return netaddr.EUI(mac).oui.registration().org
        except Exception:
            return ''
except ImportError:          # the OUI columns stay empty without netaddr
    def oui(mac: str) -> str:
        return ''

PDU_VENDORS = ('APC by Schneider', 'American Power Conversion', 'Raritan', 'Eaton', 'Vertiv', 'Geist', 'Server Technology', 'Liebert', 'CyberPower', 'Tripp Lite')
AP_PLATFORM = re.compile(r'^(cisco\s+)?(AIR-|C91\d\d|CW91\d\d|C9\d{3}AX|MR\d)', re.I)


@dataclass
class Sheet:
    name: str
    grid: list = field(default_factory=list)          # rows of cells, row 1 first
    header_row: int | None = 1
    marks: dict = field(default_factory=dict)          # row number -> 'title' | 'section' | 'header' | 'kpi' | 'note' | 'sub'
    note: str = ''                                     # placeholder note: what this sheet needs
    fills: dict = field(default_factory=dict)          # (row, col) -> hex fill
    links: dict = field(default_factory=dict)          # (row, col) -> sheet name
    hidden: bool = False
    tab: str | None = None
    widths: dict = field(default_factory=dict)
    freeze: str | None = None
    autofilter: bool = True

    @property
    def headers(self):
        return self.grid[self.header_row - 1] if self.header_row and len(self.grid) >= self.header_row else []

    @property
    def rows(self):
        return self.grid[self.header_row:] if self.header_row else self.grid


def _sheet(name, rows=None, headers=None, **kw) -> Sheet:
    s = SPEC.get(name, {})
    hdr = headers if headers is not None else list(s.get('headers') or [])
    sh = Sheet(name, grid=[hdr] + [list(r) for r in (rows or [])], header_row=1,
               hidden=s.get('hidden', False), tab=s.get('tab'), widths=s.get('widths', {}),
               freeze=('A2' if s.get('freeze') else None))
    for k, v in kw.items():
        setattr(sh, k, v)
    return sh


def _placeholder(name, needs) -> Sheet:
    sh = _sheet(name, [])
    sh.note = needs
    return sh


# --------------------------------------------------------------------------------------------------- helpers
def _base(name: str) -> str:
    return re.split(r'\.', (name or '').strip())[0] if name and not re.match(r'^\d+\.\d+\.\d+\.\d+$', name.strip()) else (name or '').strip()


def _plat(p: str) -> str:
    return re.sub(r'^cisco\s+', '', (p or '').strip(), flags=re.I)


def _mac_colon(m: str) -> str:
    h = re.sub(r'[^0-9a-fA-F]', '', m or '').lower()
    return ':'.join(h[i:i + 2] for i in range(0, 12, 2)) if len(h) == 12 else (m or '')


def _mac_dot(m: str) -> str:
    h = re.sub(r'[^0-9a-fA-F]', '', m or '').lower()
    return '.'.join(h[i:i + 4] for i in range(0, 12, 4)) if len(h) == 12 else (m or '')


def _vlan_list(text) -> list[int]:
    out = []
    for part in re.split(r'[,\s]+', str(text or '')):
        m = re.match(r'^(\d+)(?:-(\d+))?$', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2) or m.group(1))
            if b - a < 5000:
                out.extend(range(a, b + 1))
    return out


def _vlan_ranges(vs) -> str:
    vs = sorted(set(vs))
    out, i = [], 0
    while i < len(vs):
        j = i
        while j + 1 < len(vs) and vs[j + 1] == vs[j] + 1:
            j += 1
        out.append(str(vs[i]) if i == j else '%d-%d' % (vs[i], vs[j]))
        i = j + 1
    return ','.join(out)


def _ports_in_pid(pid: str) -> int:
    m = re.search(r'-(?:C)?(\d{2})(?=[A-Z]|$|-)', pid or '') or re.search(r'(?:MS|BMS|CMS|HMS|IMS|MMS|MX)(\d{2})', pid or '')
    return int(m.group(1)) if m else 0


def _member_of(port: str) -> int:
    m = re.match(r'^[A-Za-z-]+(\d+)/(\d+)/(\d+)$', port or '')
    return int(m.group(1)) if m else 1


def _hosts_text(hosts, limit):
    hosts = sorted(set(hosts))
    return 'Too many to list' if len(hosts) > limit else ', '.join(hosts)


class Ctx:
    """Everything the sheet builders share."""

    def __init__(self, devices, T, site='', source='', captured='', settings=None, previous=None):
        self.T, self.site, self.source, self.captured = T, site, source, captured
        self.S = dict(DEFAULTS, **(settings or {}))
        self.prev = previous or {}
        self.now = dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.devices = sorted(devices, key=lambda d: d.hostname.upper())
        self.by = {d.hostname: d for d in self.devices}
        self.names_lower = {d.hostname.lower(): d.hostname for d in self.devices}
        self.cfg = {d.hostname: parse_config(d.config, d.platform) for d in self.devices}
        self.it_re = re.compile(self.S['it_host_pattern'])
        try:
            self.ot_re = re.compile(self.S['ot_host_pattern']) if self.S.get('ot_host_pattern') else None
        except re.error:
            self.ot_re = None
        self.eol = set(self.S.get('eol_pids') or [])

        def rows(name):
            t = T.get(name)
            return [dict(zip(t.columns, r)) for r in t.rows] if t else []
        self.dev = {r['Hostname']: r for r in rows('Devices')}
        self.ifs = rows('Interfaces')
        self.ifs_by = collections.defaultdict(list)
        for r in self.ifs:
            self.ifs_by[r['Hostname']].append(r)
        self.nbrs = rows('Neighbours')
        self.mac = rows('MAC table')
        self.arp = rows('ARP')
        self.inv = rows('Inventory')
        self.vlans = rows('VLANs')
        self.trunks = {(r['Hostname'], r['Port']): r for r in rows('Trunks')}
        self.ipif = rows('IP interfaces')

        # MAC counts per port (dynamic entries only, as NEET counts them)
        self.mac_count = collections.Counter()
        self.port_macs = collections.defaultdict(list)
        for r in self.mac:
            if str(r.get('Type', '')).upper().startswith('DYNAMIC'):
                self.mac_count[(r['Hostname'], r['Port'])] += 1
                self.port_macs[(r['Hostname'], r['Port'])].append(r['MAC'])
        self.ip_of_mac = {}
        for r in self.arp:
            self.ip_of_mac.setdefault(_mac_dot(r['MAC']), r['IP address'])
        # CDP / LLDP neighbour on a port
        self.cdp_on = {}
        self.lldp_on = {}
        for d in self.devices:
            for r in P.ntc(d, 'show cdp neighbors detail'):
                lp = P.short_if(r.get('local_interface', ''))
                self.cdp_on[(d.hostname, lp)] = {
                    'host': P.neighbour_name(r.get('neighbor_name') or r.get('chassis_id', '')),
                    'ip': r.get('mgmt_address') or r.get('interface_ip') or '',
                    'platform': _plat(r.get('platform', '')),
                    'port': P.short_if(r.get('neighbor_interface', '')),
                    'caps': r.get('capabilities', ''), 'version': r.get('neighbor_description', '')}
            for r in P.ntc(d, 'show lldp neighbors detail'):
                lp = P.short_if(r.get('local_interface', ''))
                if lp:
                    self.lldp_on[(d.hostname, lp)] = {'host': P.neighbour_name(r.get('neighbor_name', '')), 'raw': r}
        # stack members and per-member rows for Devices and Serials
        self.members = {}
        inv_by_sn = {}
        for r in self.inv:
            if r.get('Serial'):
                inv_by_sn[(r['Hostname'], r['Serial'])] = r
        for d in self.devices:
            h = d.hostname
            info = self.dev.get(h, {})
            if d.platform == 'cisco_nxos':
                ch = next((r for r in self.inv if r['Hostname'] == h and r['Name'].lower() == 'chassis'), None)
                ms = [{'num': 1, 'serial': (ch or {}).get('Serial') or info.get('Serial(s)', ''),
                       'pid': (ch or {}).get('PID') or info.get('Model', ''), 'mac': '', 'version': info.get('Version', '')}]
            else:
                ms = P.parse_stack(d.output('show version')) or [{'num': 1, 'serial': info.get('Serial(s)', ''), 'model': info.get('Model', '')}]
                if len(ms) == 1 and str(info.get('Model', '')).startswith('1783-MS'):
                    # Stratix 8000/8300: NEET lists each expansion module (1783-MX..) as a member
                    for i, r in enumerate([r for r in self.inv if r['Hostname'] == h and str(r['PID']).startswith('1783-MX')], 2):
                        ms.append({'num': i, 'serial': r['Serial'], 'model': r['PID'], 'expansion': True, 'version': ''})
                for m in ms:
                    r = inv_by_sn.get((h, m.get('serial')))
                    m['pid'] = (r or {}).get('PID') or m.get('model') or info.get('Model', '')
                    m.setdefault('version', info.get('Version', ''))
            first = min(m['num'] for m in ms)
            for m in ms:
                m['host'] = h if m['num'] == first else '%s-%d' % (h, m['num'])
            self.members[h] = ms
        self.wlcs = [d for d in self.devices if W.is_wlc(d)]
        # a WLC's management IP: the controller IP its APs join (when no captured switch reports it)
        self.wlc_ip = {}
        for d in self.wlcs:
            ips = collections.Counter(a.get('primary') for a in W.ap_inventory(d) if re.match(r'^\d+\.\d+\.\d+\.\d+$', a.get('primary') or '')
                                      and a.get('primary') != '0.0.0.0')
            if ips:
                self.wlc_ip[d.hostname] = ips.most_common(1)[0][0]
        self.mgmt = {h: self._mgmt(h) for h in self.by}

    # ---- facts per device
    def svis(self, h):
        """[(vlan or interface, ip, mask, secondary, description, helper)] from the config, IP Info order"""
        out = []
        for name, i in self.cfg[h].interfaces.items():
            for ip, mask, sec in i.ips:
                m = re.match(r'^Vl(?:an)?(\d+)$', name, re.I)
                out.append((m.group(1) if m else name, ip, mask, sec, i.description, i.helper))
        return out

    def _mgmt(self, h):
        """(ip, expected ip, source, status, details) - the management IP NEET puts in Devices and Serials"""
        reported = self.dev.get(h, {}).get('Mgmt IP') or ''
        mv = str(self.S['mgmt_vlan'])
        svi = next((ip for v, ip, mask, sec, desc, helper in self.svis(h) if str(v) == mv and not sec), '')
        if svi:
            if reported and reported != svi:
                return svi, svi, 'VLAN %s SVI' % mv, 'FIXED', 'Set to the VLAN %s mgmt SVI %s (was %s).' % (mv, svi, reported)
            return svi, svi, 'VLAN %s SVI' % mv, 'OK', 'Management IP is the VLAN %s SVI.' % mv
        ip = self.chosen_ip(h)
        if self.zone(h)[0] == 'OT':
            return ip, '', 'VLAN %s SVI' % mv, 'FAIL', ('No VLAN %s SVI with an IP found in the config. Not yet migrated to the '
                                                      'site-managed mgmt VLAN.' % mv)
        return ip, ip, 'Neighbour-reported IP', 'OK' if ip else 'FAIL', 'IP the CDP/LLDP neighbours report.' if ip else 'No management IP found.'

    def chosen_ip(self, h):
        """the mgmt IP neighbours report, unless that is an out-of-band mgmt0 and the switch has a VLAN SVI"""
        mv = str(self.S['mgmt_vlan'])
        svi = next((ip for v, ip, mask, sec, desc, helper in self.svis(h) if str(v) == mv and not sec), '')
        if svi:
            return svi
        reported = self.dev.get(h, {}).get('Mgmt IP') or self.wlc_ip.get(h, '')
        own = [ip for v, ip, mask, sec, desc, helper in self.svis(h) if not sec and str(v).isdigit()]
        oob = {ip for v, ip, mask, sec, desc, helper in self.svis(h) if str(v).lower().startswith('mgmt')}
        return reported if reported and reported not in oob else (own[0] if own else reported)

    def zone(self, h):
        """(zone, reason, managed)"""
        if self.it_re.match(h):
            return 'IT', 'IT - standard IT hostname', 'IT-managed'
        if self.ot_re and self.ot_re.match(h):
            return 'OT', 'OT - standard OT hostname', 'Plant-owned'
        ip = self.chosen_ip(h)
        for v, sip, mask, sec, desc, helper in self.svis(h):
            if sip == ip or (ip and network_of(ip, mask) == network_of(sip, mask)):
                net = network_of(sip, mask)
                try:
                    plen = ipaddress.IPv4Network('0.0.0.0/%s' % mask).prefixlen
                except ValueError:
                    plen = ''
                name = self.net_name(net, mask) or self.site_vlan_name(v) or self.vlan_name(h, v)
                return 'OT', 'OT - mgmt in %s/%s (VLAN %s%s)' % (net, plen, v, (' ' + name) if name else ''), 'Plant-owned'
        return 'OT', 'OT - hostname (non-standard name)', 'Plant-owned'

    def vlan_name(self, h, v):
        for r in self.vlans:
            if r['Hostname'] == h and str(r['VLAN']) == str(v):
                return r['Name'] or ''
        return ''

    def net_name(self, net, mask):
        """the VLAN name on the switch that routes this subnet (the L3 owner), as NEET's Networks sheet names it"""
        if not hasattr(self, '_nn'):
            self._nn = {}
            order = sorted(self.by, key=lambda x: (not self.cfg[x].ip_routing, x))
            for hh in order:
                for vv, ip, m, sec, desc, helper in self.svis(hh):
                    k = (network_of(ip, m), m)
                    if k not in self._nn:
                        n = self.vlan_name(hh, vv)
                        n = '' if (not n or n == 'default' or re.match(r'^VLAN\d{4}$', n)) else n
                        if n or desc:
                            self._nn[k] = n or desc
        return self._nn.get((net, mask), '')

    def site_vlan_name(self, v):
        """the most used real name for a VLAN across the site (default 'VLAN0330' style names skipped)"""
        if not hasattr(self, '_svn'):
            c = collections.defaultdict(collections.Counter)
            for r in self.vlans:
                n = r['Name'] or ''
                if n and n != 'default' and not re.match(r'^VLAN\d{4}$', n):
                    c[str(r['VLAN'])][n] += 1
            self._svn = {k: v.most_common(1)[0][0] for k, v in c.items()}
        return self._svn.get(str(v), '')

    def role(self, h):
        d = self.by.get(h)
        if d is not None and W.is_wlc(d):
            return 'WLC'
        u = h.upper()
        for key, role in (('SWC', 'Core'), ('SWD', 'Distribution'), ('SWA', 'Access'), ('SWS', 'Server'), ('WLC', 'WLC'),
                          ('FWL', 'Firewall'), ('RTR', 'Router'), ('CON', 'Console')):
            if re.search(key + r'\d', u):
                return role
        return 'Other'


# ======================================================================================== sheets
DNS_INDEX = ['DNS', 'Reverse DNS, forward check and 2 pings for every IP seen on the site, with the switch, port, access/trunk and VLANs it is on.',
             'Missing or wrong PTR records; addresses that do not answer; where each device is plugged in.', 'DATA', 'Customer']


def dns_sheet(rows=None, note='') -> Sheet:
    from .netcheck import HEADERS
    from .netcheck import COL_RESULT, COL_MATCH
    sh = Sheet('DNS', grid=[list(HEADERS)] + [list(r) for r in (rows or [])], header_row=1, freeze='B2',
               widths={'A': 16, 'B': 38, 'C': 18, 'D': 13, 'E': 11, 'F': 11, 'G': 16, 'H': 30, 'I': 22, 'J': 11, 'K': 30,
                       'L': 16, 'M': 26, 'N': 22, 'O': 30, 'P': 19})
    sh.note = note
    col = {'Reachable': 'FFC6EFCE', 'No reply': 'FFFFC7CE'}
    for i, r in enumerate(rows or [], 2):
        sh.fills[(i, COL_RESULT)] = col.get(r[COL_RESULT - 1], 'FFFFEB9C')
        if r[COL_MATCH - 1] == 'No':
            sh.fills[(i, COL_MATCH)] = 'FFFFC7CE'
    return sh


def set_dns(book: dict, rows, note='') -> None:
    """put the DNS results into a built book (after IP Routes)"""
    book['sheets']['DNS'] = dns_sheet(rows, note)


def index_sheet(ctx, built) -> Sheet:
    rows = [list(r) for r in LAYOUT['index'][1:]]
    at = next((i for i, r in enumerate(rows) if r[0] == 'IP Routes'), len(rows) - 1)
    rows.insert(at + 1, list(DNS_INDEX))
    rows.append(['EXTRA (Site Book)', None, None, None, None])
    extra_text = {
        'Links': ('Links between captured devices, both ends side by side, each once.', 'Native VLAN / access-trunk mismatches, links seen from one end.'),
        'STP roots': ('Root bridge per VLAN / MST instance on every switch.', 'Where each VLAN is rooted; switches that disagree.'),
        'STP blocked': ('Ports in blocking / alternate state.', 'Redundant uplinks that are blocking, and any that should not be.'),
        'STP ports': ('Every port per VLAN: role, state, cost.', 'STP drill-down.'),
        'Site VLANs': ('Each VLAN once across the site: names used and STP roots seen.', 'Different names for one VLAN; split STP domains.'),
        'PoE': ('PoE ports: watts drawn, device, class.', 'PoE load per switch.'),
        'CLI check': ('Every command per device: ok, not supported, feature off, empty, FAILED, MISSING.', 'Which commands to recapture.'),
    }
    for n in EXTRA:
        a, b = extra_text[n]
        rows.append([n, a, b, 'EXTRA', 'WWT only'])
    marks, links = {}, {}
    for i, r in enumerate(rows, 2):
        if r[0] and not r[1] and not r[3]:
            marks[i] = 'section'
        elif r[0] in built or r[0] in EXTRA or r[0] == 'DNS':
            links[(i, 1)] = r[0]
    sh = _sheet('Index', rows)
    sh.marks, sh.links = marks, links
    return sh


def capture_audit(ctx) -> Sheet:
    want = ['show inventory', 'show version', 'show cdp neighbors', 'show cdp neighbors detail', 'show lldp neighbors',
            'show lldp neighbors detail', 'show vlan', 'show interfaces status', 'show interfaces trunk', 'show interfaces',
            'show mac address-table', 'show ip arp', 'show spanning-tree']
    prev_cmds = ctx.prev.get('commands', {})
    rows = []
    ok = 0
    seen_by = collections.defaultdict(set)
    for n in ctx.nbrs:
        seen_by[n['Neighbour'].lower()].add(n['Hostname'])
    for d in ctx.devices:
        have = {canonical(c.text) for c in d.commands if c.status in ('ok', 'invalid', 'disabled', 'empty')}
        missing = [w for w in want if w not in have and not (w == 'show vlan' and d.platform == 'cisco_nxos' and 'show vlan brief' in have)]
        failed = [c.text for c in d.commands if c.status == 'failed']
        if not d.config:
            missing.append('running-config')
        verdict = 'OK' if not missing and not failed else 'SHORT'
        lack = ''
        if failed:
            lack = 'Collector failed on: %s' % ', '.join(failed)
        elif missing:
            lack = 'Without %s the book will miss %s.' % (', '.join(missing), 'its config facts' if missing == ['running-config'] else 'those sheets for this switch')
        last = ''
        if prev_cmds:
            pc = prev_cmds.get(d.hostname)
            extra = {c for c in (pc or []) if c.startswith('show') and not c.startswith('show run') and not c.startswith('show start')} - have
            last = 'not captured last time' if pc is None else ('same as last time' if not extra else 'had %d more command(s) last time: %s' % (len(extra), ', '.join(sorted(extra))))
        sb = seen_by.get(d.hostname.lower(), set())
        seen = 'seen by %d switch(es)' % len(sb) if sb else 'no neighbour names it'
        files = ', '.join(os.path.basename(f) for f in d.files)
        size = sum(os.path.getsize(f) for f in d.files if os.path.exists(f))
        kind = {'cisco_nxos': 'NX-OS', 'cisco_xe': 'IOS-XE', 'cisco_ios': 'IOS'}.get(d.platform, d.platform)
        if verdict == 'OK' and not lack:
            ok += 1
        rows.append([d.hostname, verdict, lack, ', '.join(missing + failed), last, seen, files, kind, '%d KB' % round(size / 1024)])
    # live neighbours with no capture
    nc = not_captured(ctx)
    for name, info in sorted(nc.items()):
        rows.append([name, 'seen by %d switch(es) in CDP / LLDP - not captured' % len(info['seen_on']),
                     'Live but not captured - no data for it this run; collect it.', 'everything', '', 'yes', '', info['platform'], ''])
    sh = Sheet('Capture Audit', tab=SPEC['Capture Audit']['tab'])
    sh.grid = [['CAPTURE AUDIT  %s  %s' % (ctx.now[:16], ctx.source), 'CHECK'],
               ['%d switch capture(s) checked; %d network neighbour(s) seen in CDP/LLDP with no capture.' % (len(ctx.devices), len(nc))],
               ['Checked: inventory, version, running-config, CDP, CDP detail, LLDP, LLDP detail, VLAN, interface status, trunk, '
                'interfaces, MAC, ARP, spanning-tree.'],
               [],
               ['Hostname', 'Verdict', 'Warning - what the book will lack', 'Missing now',
                'Last time (%s)' % (ctx.prev.get('date', '')[:10].replace('-', '') or 'no previous book'),
                'Seen in CDP / LLDP now?', 'File', 'Kind', 'Size'],
               ['%d OK%s' % (ok, ', same as last time' if prev_cmds else ''), 'OK']] + rows
    sh.header_row = 5
    sh.marks = {1: 'title', 2: 'sub', 3: 'sub', 5: 'header', 6: 'kpi'}
    sh.widths = SPEC['Capture Audit']['widths']
    for i, r in enumerate(rows, 7):
        if r[1] != 'OK':
            sh.fills[(i, 2)] = 'FFFFC7CE'
    return sh


def self_pattern(ctx):
    return ctx.S.get('check_ignore', DEFAULT_IGNORE)


def not_captured(ctx) -> dict:
    """Network neighbours (switches / routers, not APs or phones) that nobody captured. Worked out once per build."""
    if getattr(ctx, '_nc', None) is not None:
        return ctx._nc
    out = {}
    for n in ctx.nbrs:
        name = n['Neighbour']
        if not name or name.lower() in ctx.names_lower:
            continue
        caps = (n.get('Capabilities') or '')
        plat = _plat(n.get('Platform') or '')
        if ignored(name, plat, caps, plat, self_pattern(ctx)):
            continue
        if not re.search(r'Switch|Router|\bB\b|\bR\b', caps) and not re.match(r'(WS-|C9|N\dK|1783-|IE-|MS\d)', plat):
            continue
        e = out.setdefault(name, {'ip': n.get('Mgmt IP') or '', 'platform': plat, 'via': set(), 'seen_on': []})
        e['via'].update(x.strip() for x in n['Protocol'].split('+'))
        e['seen_on'].append((n['Hostname'], n['Local port']))
        e['ip'] = e['ip'] or n.get('Mgmt IP') or ''
    ctx._nc = out
    return out


def devices_not_in_tools(ctx) -> Sheet:
    rows = []
    nc = not_captured(ctx)
    for n in ctx.nbrs:
        if n['Neighbour'] in nc:
            rows.append([n['Hostname'], n['Local port'], n['Neighbour port'], n['Neighbour'], n.get('Mgmt IP') or '',
                         _plat(n.get('Platform') or ''), n['Protocol'], ctx.mac_count.get((n['Hostname'], n['Local port'])) or ''])
    return _sheet('Devices not in Tools', rows)


def file_capture_issues(ctx) -> Sheet:
    nc = not_captured(ctx)
    short = [d.hostname for d in ctx.devices if any(c.status == 'failed' for c in d.commands)]
    caps = sorted(d.captured for d in ctx.devices if d.captured)
    old = [d.hostname for d in ctx.devices if d.captured and caps and d.captured[:10] < caps[len(caps) // 2][:10]]
    sh = Sheet('File Capture Issues', hidden=True, tab=SPEC['File Capture Issues']['tab'], widths=SPEC['File Capture Issues']['widths'])
    sh.grid = [['File Capture Issues'], ['Source: %s' % ctx.source], [], ['SUMMARY'],
               ['Neighbours seen in CDP/LLDP with no capture file:', len(nc)],
               ['Switches that did not run important commands:', len(short)],
               ['Switches captured before the main run (%s):' % (caps[len(caps) // 2][:10] if caps else '-'), len(old)],
               [], ['1. NEIGHBOURS SEEN IN CDP/LLDP BUT NOT CAPTURED (no log file)'],
               ['Remote Host', 'Remote IP', 'Platform', 'Seen Via', 'Seen On']]
    for name, e in sorted(nc.items()):
        sh.grid.append([name, e['ip'], e['platform'], ' + '.join(sorted(e['via'])), ', '.join('%s %s' % s for s in e['seen_on'][:4])])
    sh.grid += [[], ['2. SWITCHES WITH COMMANDS THE COLLECTOR FAILED ON'], ['Host', 'Commands']]
    for d in ctx.devices:
        f = [c.text for c in d.commands if c.status == 'failed']
        if f:
            sh.grid.append([d.hostname, ', '.join(f)])
    sh.header_row = 10
    sh.marks = {1: 'title', 2: 'sub', 4: 'section', 9: 'section', 10: 'header'}
    n = 10 + len(nc) + 2
    sh.marks[n] = 'section'
    sh.marks[n + 1] = 'header'
    sh.autofilter = False
    return sh


def command_capture_details(ctx) -> Sheet:
    rows = []
    for d in ctx.devices:
        for c in d.commands:
            if canonical(c.text) in ('login', 'enable'):
                continue
            rows.append([d.hostname, c.status, c.text, d.captured])
    return _sheet('Command Capture Details', rows, headers=['Filename', 'Result', 'Command', 'Last Captured'])


def file_details(ctx) -> Sheet:
    return _sheet('File Details', [[d.hostname, d.captured] for d in ctx.devices])


def capture_have(ctx) -> Sheet:
    rows = []
    for d in ctx.devices:
        kind = {'cisco_nxos': 'NX-OS', 'cisco_xe': 'IOS', 'cisco_ios': 'IOS'}.get(d.platform, d.platform)
        cmds = [c.text for c in d.commands if c.status == 'ok' and canonical(c.text) not in ('login', 'enable')]
        files = '+'.join(os.path.basename(f) for f in d.files)
        if d.config:
            cmds.insert(0, 'show running-config')
        rows.append([ctx.source, '%d|%s' % (len(ctx.devices), (d.captured or '').replace('-', '').replace(':', '').replace(' ', '')),
                     d.hostname, '|'.join([kind, files] + cmds)])
    return _sheet('zz_Capture_Have', rows)


def capture_summary(ctx) -> Sheet:
    """One row per switch: Current / OLD / CONFIG ONLY, capture dates, days behind the newest."""
    caps = sorted(d.captured for d in ctx.devices if d.captured)
    newest = caps[-1] if caps else ''
    nc = not_captured(ctx)
    sh = Sheet('Capture Summary', tab=SPEC['Capture Summary']['tab'])
    sh.grid = [['Capture Summary'],
               ['Newest capture %s. A switch is OLD when its capture is more than 7 days behind the newest; CONFIG ONLY when there is '
                'a config but no show commands.' % (newest[:16] or '-')],
               ['%d switch(es) captured, %d network neighbour(s) to collect.' % (len(ctx.devices), len(nc))],
               [],
               ['Hostname', 'Status', 'Live capture', 'Config capture', 'Days behind', 'Seen in CDP / LLDP', 'Action']]
    seen = collections.Counter(n['Neighbour'].lower() for n in ctx.nbrs)
    for d in ctx.devices:
        live = [c for c in d.commands if c.status == 'ok' and canonical(c.text) not in ('login', 'enable')]
        behind = ''
        if d.captured and newest:
            try:
                behind = (dt.datetime.fromisoformat(newest) - dt.datetime.fromisoformat(d.captured)).days
            except ValueError:
                behind = ''
        status = 'CONFIG ONLY' if d.config and not live else ('OLD' if isinstance(behind, int) and behind > 7 else 'Current')
        act = {'CONFIG ONLY': 'Recollect the show commands', 'OLD': 'Recollect - capture is old'}.get(status, '')
        sh.grid.append([d.hostname, status, d.captured if live else '', d.captured if d.config else '', behind,
                        'yes (%d)' % seen[d.hostname.lower()] if seen[d.hostname.lower()] else 'no', act])
    for name, e in sorted(nc.items()):
        sh.grid.append([name, 'NOT CAPTURED', '', '', '', 'yes (%d)' % len(e['seen_on']), 'Collect - live on the network, no capture'])
    sh.header_row = 5
    sh.marks = {1: 'title', 2: 'sub', 3: 'sub', 5: 'header'}
    sh.widths = {'A': 34, 'B': 15, 'C': 20, 'D': 20, 'E': 12, 'F': 18, 'G': 44}
    for i, r in enumerate(sh.grid[5:], 6):
        if r[1] in ('OLD', 'CONFIG ONLY', 'NOT CAPTURED'):
            sh.fills[(i, 2)] = 'FFFFEB9C' if r[1] == 'OLD' else 'FFFFC7CE'
    return sh


def hw_ip_validation(ctx, ds_rows) -> Sheet:
    sh = Sheet('HW IP Validation', tab=SPEC['HW IP Validation']['tab'], widths=SPEC['HW IP Validation']['widths'])
    changes = []
    prev = ctx.prev.get('devices') or {}
    if prev:
        cur = {r[0]: r for r in ds_rows}
        for host, r in cur.items():
            p = prev.get(host)
            if p is None:
                changes.append(['ADDED', host, r[3], r[4] or 'No capture', 'New in this import.'])
                continue
            diffs = []
            for i, lab, key in ((3, 'PID', 'PID'), (4, 'SN', 'SN'), (5, 'MAC', 'Mac Address'), (2, 'IP', 'IP')):
                a, b = (p.get(key) or ''), (r[i] or '')
                if str(a).strip().lower() in ('no capture', 'tbd', 'n/a', 'none reported') or len(str(a)) > 60:
                    continue
                if a and b and str(a) != str(b):
                    diffs.append('%s: %s -> %s' % (lab, a, b))
            if diffs:
                changes.append(['CHANGED', host, r[3], r[4], '; '.join(diffs)])
        # a previous book often covers more capture folders (IT and OT); only devices this set should have are 'REMOVED'
        live = {n['Neighbour'].lower() for n in ctx.nbrs}
        bases = {re.sub(r'-\d+$', '', h_) for h_ in cur}
        outside = 0
        for host, p in prev.items():
            if host in cur:
                continue
            base = re.sub(r'-\d+$', '', host)
            if base in bases:
                changes.append(['REMOVED', host, p.get('PID', ''), p.get('SN') or 'No capture', 'Stack member / module no longer in the capture.'])
            elif base.lower() in live:
                changes.append(['NOT CAPTURED', host, p.get('PID', ''), p.get('SN') or '', 'Still seen in CDP/LLDP, but not in this capture set - collect it.'])
            else:
                outside += 1
        a = sum(1 for c in changes if c[0] == 'ADDED')
        ch = sum(1 for c in changes if c[0] == 'CHANGED')
        rm = sum(1 for c in changes if c[0] in ('REMOVED', 'NOT CAPTURED'))
        title = 'WHAT CHANGED IN THIS HW IMPORT - %s%s' % (ctx.now[:16], ('        *** %d DEVICE(S) MISSING SINCE THE LAST CAPTURE ***' % rm) if rm else '')
        sub = '%d added, %d changed, %d missing (compared with %s).%s' % (
            a, ch, rm, ctx.prev.get('name') or 'the previous book',
            ('  %d device(s) in the previous book are outside this capture set (not seen by these switches) and are not listed.' % outside) if outside else '')
    else:
        title = 'WHAT CHANGED IN THIS HW IMPORT - %s' % ctx.now[:16]
        sub = 'No previous site book to compare with. Choose one on the New site book page (or build this site again) to see changes.'
    sh.grid = [[title], [sub], ['Change', 'Host', 'PID', 'SN', 'Detail']] + changes
    sh.marks = {1: 'title', 2: 'sub', 3: 'header'}
    r0 = len(sh.grid) + 2
    sh.grid += [[], ['WLC HA STATE - is the PRIMARY running the pair?'],
                ['State', 'Controller', 'Unit', 'Local State', 'Peer State', 'Mode / Port', 'Detail'],
                *([r for d in ctx.wlcs for r in W.parse_ha(d)] or
                  [['NO DATA', '', '', '', '', '', 'No WLC captures in this set - add the WLC with \'show redundancy summary\'.']]), []]
    sh.marks[r0] = 'section'
    sh.marks[r0 + 1] = 'header'
    hdr_row = len(sh.grid) + 1
    sh.grid.append(['Host', 'Role', 'IP in Devices and Serials', 'Expected IP', 'Expected Source', 'Status', 'Details'])
    sh.marks[hdr_row] = 'header'
    for d in ctx.devices:
        ip, exp, src, st, det = ctx.mgmt[d.hostname]
        zone = ctx.zone(d.hostname)[0]
        role = 'OT Site-Managed' if zone == 'OT' else 'IT %s' % ctx.role(d.hostname)
        for m in ctx.members[d.hostname]:
            sh.grid.append([m['host'], role, ip, exp, src, st, det])
            sh.fills[(len(sh.grid), 6)] = {'OK': 'FFC6EFCE', 'FIXED': 'FFFFEB9C', 'FAIL': 'FFFFC7CE'}.get(st)
    sh.header_row = hdr_row
    for i, c in enumerate(changes, 4):
        sh.fills[(i, 1)] = {'ADDED': 'FFC6EFCE', 'CHANGED': 'FFFFEB9C', 'REMOVED': 'FFFFC7CE', 'NOT CAPTURED': 'FFFFC7CE'}[c[0]]
    return sh


def cdp_rows(ctx):
    rows = []
    for d in ctx.devices:
        for r in P.ntc(d, 'show cdp neighbors detail'):
            rows.append([d.hostname, P.short_if(r.get('local_interface', '')), P.short_if(r.get('neighbor_interface', '')),
                         P.neighbour_name(r.get('neighbor_name') or r.get('chassis_id', '')),
                         r.get('mgmt_address') or r.get('interface_ip') or '', _plat(r.get('platform', ''))])
    return rows


def cdp_changes(ctx, cur_rows) -> Sheet:
    sh = Sheet('CDP Changes', tab=SPEC['CDP Changes']['tab'], widths=SPEC['CDP Changes']['widths'])
    prev = ctx.prev.get('cdp')
    hdr = ['Change', 'Host', 'Local Interface', 'Remote Host', 'Remote Interface', 'Remote IP', 'Remote Platform', 'Was / why']
    if not prev:
        sh.grid = [['CDP Changes - %s' % ctx.now[:16]],
                   ['No previous site book to compare with. Choose one on the New site book page (or build this site again) to see changes.'],
                   [], [], [], hdr]
    else:
        cur = {(r[0], r[1]): r for r in cur_rows}
        old = {(r[0], r[1]): r for r in prev}
        out = []
        captured_now = {d.hostname for d in ctx.devices}
        for k, r in sorted(cur.items()):
            o = old.get(k)
            if o is None:
                out.append(['NEW'] + r + ['new neighbour on %s %s' % k])
            elif (o[3], o[2]) != (r[3], r[2]):
                out.append(['CHANGED'] + r + ['was %s %s' % (o[3], o[2])])
        for k, o in sorted(old.items()):
            if k not in cur and o[0] in captured_now:
                out.append(['GONE'] + list(o) + ['no longer seen from %s on %s' % k])
        n_new = sum(1 for r in out if r[0] == 'NEW')
        n_ch = sum(1 for r in out if r[0] == 'CHANGED')
        n_gone = sum(1 for r in out if r[0] == 'GONE')
        sh.grid = [['CDP Changes - %s' % ctx.now[:16]],
                   ['CDP Info compared with the previous book (%s): %d new, %d changed, %d gone.' % (ctx.prev.get('name', ''), n_new, n_ch, n_gone)],
                   ['NEW = a neighbour not seen last time;  CHANGED = same local port, different neighbour or port;'],
                   ['GONE = a captured switch no longer sees that neighbour. Switches not captured this time are not counted as GONE.'],
                   [], hdr] + out
        for i, r in enumerate(out, 7):
            sh.fills[(i, 1)] = {'NEW': 'FFC6EFCE', 'CHANGED': 'FFFFEB9C', 'GONE': 'FFFFC7CE'}[r[0]]
    sh.header_row = 6
    sh.marks = {1: 'title', 2: 'sub', 3: 'sub', 4: 'sub', 6: 'header'}
    return sh


def devices_and_serials(ctx) -> list:
    rows = []
    prev = ctx.prev.get('devices') or {}
    keep_cols = list(range(1, 2)) + list(range(6, 23)) + [27]       # engineer-entered columns carried forward
    hdr = SPEC['Devices and Serials']['headers']
    for d in ctx.devices:
        h = d.hostname
        info = ctx.dev.get(h, {})
        cfg = ctx.cfg[h]
        ip = ctx.mgmt[h][0]
        zone, reason, managed = ctx.zone(h)
        for m in ctx.members[h]:
            pid = m.get('pid') or ''
            series = ''
            if pid.startswith('1783-'):
                series = 'Stratix 8000/8300 expansion' if m.get('expansion') else {'CMS': 'Stratix 5200', 'BMS': 'Stratix 5700', 'MS': 'Stratix 8000', 'HMS': 'Stratix 5400', 'IMS': 'Stratix 5410',
                          'MMS': 'Stratix 5100', 'SAD': 'Stratix 5950', 'ZMS': 'Stratix 5800', 'MCB': 'Stratix 5100'}.get(
                    re.match(r'1783-([A-Z]+?)(?:\d|$)', pid).group(1) if re.match(r'1783-([A-Z]+?)(?:\d|$)', pid) else '', 'Stratix')
            ptp = cfg.ptp_mode
            ptp_label = {'e2etransparent': 'Transparent clock (E2E)', 'p2ptransparent': 'Transparent clock (P2P)', 'boundary': 'Boundary clock',
                         'forward': 'Forward - passes PTP through, not a clock (config only)', 'gmc-bc': 'Grandmaster-capable boundary clock',
                         'boundary delay-req': 'Boundary clock'}.get(ptp, ('PTP (%s)' % ptp) if ptp else '')
            first = m is ctx.members[h][0]
            row = [m['host'], '', ip, pid, m.get('serial', ''), _mac_colon(m.get('mac', '')), '', '', 'No', '', '', '', '', '', '', '',
                   '', '', '', '', '', '', '', series, (m.get('version') or info.get('Version', '')) if not m.get('expansion') else '',
                   info.get('Uptime', '') if not m.get('expansion') else '',
                   ('Yes' if cfg.ip_routing else 'No') if d.config else '', '', ('Yes' if cfg.rep else 'No') if d.config else '',
                   ptp_label or ('NTP' if cfg.ntp else 'unknown'),
                   ptp or 'NO PTP', '', '', cfg.snmp_location or info.get('SNMP location') or '', zone, reason, managed]
            p = prev.get(m['host'])
            if p:
                for c in keep_cols:
                    if not row[c] and p.get(hdr[c]):
                        row[c] = p.get(hdr[c])
            rows.append(row)
    return rows


def eol_devices(ctx, ds_rows) -> Sheet:
    rows = [[r[0], r[1], r[2], r[3], r[4], r[5], r[6]] for r in ds_rows if r[3] in ctx.eol or r[3].rsplit('-', 1)[0] in ctx.eol]
    sh = _sheet('EoL Devices', rows)
    if not ctx.eol:
        sh.note = 'Add end-of-life PIDs in Settings (one per line) to fill this sheet.'
    return sh


def etherchannels(ctx):
    """[(host, po, protocol, [member(flag)], trunk data, flags)]"""
    out = []
    for d in ctx.devices:
        for r in P.ntc(d, 'show etherchannel summary', 'show port-channel summary'):
            po = P.short_if(r.get('bundle_name', ''))
            mem = r.get('member_interface') or []
            st = r.get('member_interface_status') or []
            if isinstance(mem, str):
                mem, st = [mem], [st]
            members = ['%s(%s)' % (P.short_if(m), s) for m, s in zip(mem, st)]
            t = ctx.trunks.get((d.hostname, po))
            trunk = (t['Allowed VLANs'] if t else 'No Match')
            proto = r.get('bundle_protocol') or ''
            out.append((d.hostname, po, proto if proto not in ('-', '') else 'NONE', members, trunk, r.get('bundle_status', '')))
    return out


def _ec_sheet(name, ecs) -> Sheet:
    rows = []
    for h, po, proto, members, trunk, flags in ecs:
        cells = (members + [''] * 8)[:8]
        if len(members) > 8:
            cells[7] = ', '.join(members[7:])
        rows.append([h, po, proto] + cells + [trunk, flags])
    return _sheet(name, rows)


def spof(ctx, ecs) -> Sheet:
    """Port-channels running on one member or none: a member down (D), suspended (s) or only one member."""
    bad = [e for e in ecs if any(re.search(r'\((D|s|I|H|w)\)', m) for m in e[3]) or len(e[3]) == 1 or 'D' in (e[5] or '')]
    return _ec_sheet('SPOF', bad)


def stack_member_summary(ctx, ifsum) -> Sheet:
    rows = []
    for d in ctx.devices:
        h = d.hostname
        for m in ctx.members[h]:
            s = ifsum.get((h, m['num']), {})
            total = _ports_in_pid(m.get('pid', '')) or s.get('total', 0)
            used = max(0, total - s.get('in990', 0) - s.get('unused', 0))
            note = '' if re.search(r'-48U', m.get('pid', '')) else 'Not 48U'
            rows.append([h, ctx.dev.get(h, {}).get('SNMP location') or '', m['host'], m.get('pid', ''), total, s.get('in990', 0),
                         s.get('unused', 0), s.get('waps', 0), used, used, False, False, '', note])
    return _sheet('Stack_Member_Summary', rows)


def snmp_status(ctx, ds_rows):
    groups = collections.defaultdict(list)
    for r in ds_rows:
        groups[r[33] or 'NOT FOUND'].append(r[0])
    lim = int(ctx.S.get('too_many', 20))
    rows = [[k, len(v), _hosts_text(v, lim)] for k, v in sorted(groups.items(), key=lambda kv: (kv[0] == 'NOT FOUND', kv[0].lower()))]
    return rows


def addressing(ctx):
    """IP Info rows for every VLAN on every device, plus Secondary and Private lists."""
    info, secondary, private = [], [], []
    for d in ctx.devices:
        h = d.hostname
        svis = ctx.svis(h)
        by_v = collections.defaultdict(list)
        for s in svis:
            by_v[str(s[0])].append(s)
        vl = [(str(r['VLAN']), _vname(r['Name'])) for r in ctx.vlans if r['Hostname'] == h and str(r['VLAN']) not in ('1002', '1003', '1004', '1005')]
        done = set()
        for v, name in vl:
            entries = by_v.get(v)
            if entries:
                for _, ip, mask, sec, desc, helper in entries:
                    info.append([h, int(v) if v.isdigit() else v, name, ip, mask, network_of(ip, mask), desc])
            else:
                info.append([h, int(v) if v.isdigit() else v, name, '', '', '', ''])
            done.add(v)
        for v, entries in by_v.items():
            if v in done:
                continue
            for _, ip, mask, sec, desc, helper in entries:
                info.append([h, int(v) if v.isdigit() else v, _vname(ctx.vlan_name(h, v)), ip, mask, network_of(ip, mask), desc])
        for v, entries in by_v.items():
            if any(e[3] for e in entries):
                for _, ip, mask, sec, desc, helper in entries:
                    secondary.append([h, int(v) if v.isdigit() else v, _vname(ctx.vlan_name(h, v)), ip, mask, network_of(ip, mask), desc])
            for _, ip, mask, sec, desc, helper in entries:
                if is_private(ip):
                    private.append([h, int(v) if v.isdigit() else v, ip, mask, desc])
    return info, secondary, private


def _vname(n):
    """NEET leaves default names blank: 'default' and 'VLAN0330'"""
    n = n or ''
    return '' if n == 'default' or re.match(r'^VLAN\d{4}$', n) else n


def mac_tables(ctx):
    mac_rows = []
    for r in ctx.mac:
        if r['Port'] in ('CPU', '') or str(r['VLAN']).lower() == 'all':
            continue
        c = ctx.cdp_on.get((r['Hostname'], r['Port']), {})
        l = ctx.lldp_on.get((r['Hostname'], r['Port']), {})
        mac_rows.append([r['Hostname'], int(r['VLAN']) if str(r['VLAN']).isdigit() else r['VLAN'], _mac_dot(r['MAC']),
                         str(r['Type']).upper(), r['Port'], c.get('host', ''), l.get('host', ''), oui(r['MAC'])])
    # ARP with a per-VLAN count side table (J:K) as NEET lays it out
    arp_rows = []
    per_vlan = collections.Counter()
    port_of_mac = {}
    for r in ctx.mac:
        if str(r.get('Type', '')).upper().startswith('DYNAMIC'):
            port_of_mac.setdefault((r['Hostname'], _mac_dot(r['MAC'])), r['Port'])
    for r in ctx.arp:
        m = re.match(r'^Vl(?:an)?(\d+)$', r['Interface'] or '')
        if m:
            per_vlan[int(m.group(1))] += 1
        port = port_of_mac.get((r['Hostname'], _mac_dot(r['MAC'])))
        c = ctx.cdp_on.get((r['Hostname'], port), {}) if port else {}
        l = ctx.lldp_on.get((r['Hostname'], port), {}) if port else {}
        iface = r['Interface'] or ''
        iface = re.sub(r'^Vl(\d)', r'Vlan\1', iface)
        arp_rows.append([r['Hostname'], r['IP address'], _mac_dot(r['MAC']), iface, c.get('host', ''), l.get('host', ''), '', '', '', '', '',
                         oui(r['MAC'])])
    for i, (v, n) in enumerate(sorted(per_vlan.items())):
        if i < len(arp_rows):
            arp_rows[i][9], arp_rows[i][10] = v, n
        else:
            arp_rows.append([''] * 9 + [v, n, ''])
    return mac_rows, arp_rows, per_vlan


def interface_sheets(ctx):
    """Interface Info, Enhanced Interface Info, Interface Summary, NETDIA Int Status, Multi MAC lists, per-member counts."""
    pv = str(ctx.S['parking_vlan'])
    info, enh, multi, fmulti = [], [], [], []
    ifsum = {}
    netdia = []
    pdus_on = collections.Counter()
    for d in ctx.devices:
        h = d.hostname
        detail = {P.if_key(r.get('interface', '')): r for r in P.ntc(d, 'show interfaces')}
        uptime = ctx.dev.get(h, {}).get('Uptime', '')
        cnt = collections.Counter()
        for r in ctx.ifs_by.get(h, []):
            port = r['Port']
            det = detail.get(P.if_key(port), {})
            st = _status(r['Status'])
            desc = det.get('description') or (ctx.cfg[h].interfaces.get(port).description if ctx.cfg[h].interfaces.get(port) else '') or r['Description']
            info.append([h, port, desc, st, r['VLAN'], r['Duplex'], r['Speed'], r['Type'], det.get('last_input', ''),
                         det.get('last_output', ''), _num(det.get('input_packets')), _num(det.get('output_packets')), uptime,
                         r['Voice VLAN'] or '', r['CRC'] if r['CRC'] not in (None, '') else ''])
            macs = ctx.port_macs.get((h, port), [])
            c = ctx.cdp_on.get((h, port), {})
            l = ctx.lldp_on.get((h, port), {})
            mc = len(macs)
            emac = eip = eoui = ''
            if c:
                src = 'CDP + Multi-MAC' if mc > 1 else 'CDP'
            elif l.get('host'):
                src = 'LLDP + Multi-MAC' if mc > 1 else 'LLDP'
            elif mc == 1:
                src = 'Single MAC'
                emac = _mac_dot(macs[0]).upper()
                eip = ctx.ip_of_mac.get(_mac_dot(macs[0]), '')
                eoui = oui(macs[0])
            elif mc > 1:
                src = 'Multi-MAC'
            else:
                src = 'No Match'
            note = 'Multiple MACs seen on interface' if mc > 1 else ''
            if mc == 1 and any(v in eoui for v in PDU_VENDORS):
                pdus_on[(h, _member_of(port))] += 1
            enh.append([h, port, desc, st, r['VLAN'], r['Duplex'], r['Speed'], r['Type'], c.get('host', ''), c.get('ip', ''),
                        c.get('platform', ''), mc or '', emac, eip, eoui, src, note])
            if mc >= 2:
                remote = c.get('host') or ''
                multi.append([h, port, mc, desc, r['VLAN'], r['Type'], remote])
                if str(r['VLAN']).lower() not in ('trunk', 'routed') and not remote and not l.get('host') and not r.get('Port-channel'):
                    fmulti.append([h, port, mc, desc, r['VLAN'], r['Type'], ''])
            # counts
            if port.startswith('Ap'):
                continue                        # AppGigabitEthernet: internal, not a front-panel port
            mem = _member_of(port)
            nums = [m['num'] for m in ctx.members[h]]
            if len(nums) > 1 and re.match(r'^[A-Za-z]+(\d+)/\d+$', port):
                mem = int(re.match(r'^[A-Za-z]+(\d+)/\d+$', port).group(1))
            if mem not in nums:
                mem = nums[0]
            k = (h, mem)
            s = ifsum.setdefault(k, collections.Counter())
            stl = st.lower()
            s['total_seen'] += 1
            if not port.startswith('Te') and not port.startswith('Twe') and not port.startswith('Fo') and not port.startswith('Hu'):
                s['nonte'] += 1
            if stl == 'connected':
                s['connect'] += 1
            elif stl == 'notconnect':
                s['notconnect'] += 1
                if (_num(det.get('input_packets')) == 0 and _num(det.get('output_packets')) == 0 and det and not re.match(r'^[A-Za-z]+\d+/1/\d+$', port)
                        and _uptime_days(uptime) >= int(ctx.S.get('unused_min_days', 28))):
                    s['unused'] += 1
            elif stl == 'disabled':
                s['disabled'] += 1
            elif 'err' in stl:
                s['err'] += 1
            if str(r['VLAN']) == pv:
                s['in990'] += 1
            if AP_PLATFORM.match(c.get('platform', '')):
                s['waps'] += 1
            cnt.update({'connected': stl == 'connected', 'disabled': stl == 'disabled', 'err': 'err' in stl, 'notconnect': stl == 'notconnect',
                        'p990': str(r['VLAN']) == pv})
        listed = {P.if_key(r['Port']) for r in ctx.ifs_by.get(h, [])}
        for k, det in detail.items():
            name = P.short_if(det.get('interface', ''))
            if k in listed or not re.match(r'^(Po|Vl|Vlan|port-channel)', name, re.I):
                continue
            ls = (det.get('link_status') or '').lower()
            st = 'disabled' if 'admin' in ls else ('connected' if ls == 'up' else 'notconnect')
            name = re.sub(r'^Vl(\d)', r'Vlan\1', name)
            info.append([h, name, det.get('description', ''), st, 'routed' if name.startswith('Vlan') else 'trunk', '', '', det.get('hardware_type', ''),
                         det.get('last_input', ''), det.get('last_output', ''), _num(det.get('input_packets')), _num(det.get('output_packets')),
                         uptime, '', _num(det.get('crc')) if det.get('crc') not in (None, '') else ''])
        total = sum(_ports_in_pid(m.get('pid', '')) for m in ctx.members[h]) or len(ctx.ifs_by.get(h, []))
        netdia.append([h, cnt['connected'], cnt['disabled'], cnt['err'], cnt['notconnect'], cnt['p990'], total, '',
                       'int_status_%03d' % (len(netdia) + 1)])
    for k, s in ifsum.items():
        s['pdus'] = pdus_on.get(k, 0)
    summ = []
    for d in ctx.devices:
        h = d.hostname
        ms = ctx.members[h]
        tot = collections.Counter()
        for m in ms:
            tot.update(ifsum.get((h, m['num']), {}))
        tot_ports = sum(_ports_in_pid(m.get('pid', '')) for m in ms)
        summ.append([h, h, len(ms), '', tot_ports, tot['nonte'], tot['connect'], tot['notconnect'], tot['disabled'], tot['err'],
                     tot['in990'], tot['waps'], tot['pdus']])
        for m in ms:
            s = ifsum.get((h, m['num']), {})
            summ.append([h, m['host'], '', m.get('pid', ''), _ports_in_pid(m.get('pid', '')), s.get('nonte', 0), s.get('connect', 0),
                         s.get('notconnect', 0), s.get('disabled', 0), s.get('err', 0), s.get('in990', 0), s.get('waps', 0), s.get('pdus', 0)])
        for m in ms:
            s = ifsum.setdefault((h, m['num']), collections.Counter())
            s['total'] = _ports_in_pid(m.get('pid', ''))
    return info, enh, summ, netdia, multi, fmulti, ifsum


def _status(st):
    """NEET's four port states; NX-OS spellings folded in"""
    s = (st or '').strip()
    low = s.lower()
    if low.startswith('notconn') or low in ('xcvrabsen', 'sfpabsent', 'nooperm', 'noopermem', 'linkflapE', 'suspended', 'suspnd', 'sfpinvali', 'down'):
        return 'notconnect'
    if low.startswith('err'):
        return 'err-disabled'
    if low.startswith('connect') or low == 'up':
        return 'connected'
    if low.startswith('disab') or low.startswith('sfpabsen'):
        return 'disabled'
    return s


def _uptime_days(text):
    t = str(text or '')
    d = 0
    for n, unit in re.findall(r'(\d+)\s*(year|week|day)', t):
        d += int(n) * {'year': 365, 'week': 7, 'day': 1}[unit]
    return d


def _num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return v if v not in (None,) else ''


def trunk_info(ctx, ecs):
    po_of = {}
    po_flags = {}
    po_members = {}
    po_proto = {}
    for h, po, proto, members, trunk, flags in ecs:
        po_flags[(h, po)] = flags
        po_members[(h, po)] = ', '.join(re.sub(r'\(.*\)', '', m) for m in members)
        po_proto[(h, po)] = proto
        for m in members:
            po_of[(h, re.sub(r'\(.*\)', '', m))] = po
    rows = []
    for (h, port), t in sorted(ctx.trunks.items(), key=lambda kv: (kv[0][0].upper(), P.if_key(kv[0][1]))):
        cfgi = ctx.cfg[h].interfaces.get(port)
        allowed = t['Allowed VLANs']
        fwd = t['Forwarding (not pruned)']
        active = t['Allowed + active'] or 'No Match'
        fwd_txt = 'Allowed and Forwarding Match' if fwd and fwd in (active, allowed) else (fwd or 'none')
        mode = (cfgi.channel_mode if cfgi else '') or ''
        if port.startswith('Po'):
            mode = mode or next((ctx.cfg[h].interfaces[m].channel_mode for m in ctx.cfg[h].interfaces
                                 if ctx.cfg[h].interfaces[m].channel_group == port[2:] and ctx.cfg[h].interfaces[m].channel_mode), '')
        po = port if port.startswith('Po') else po_of.get((h, port), '')
        rows.append([h, port, allowed, active, fwd_txt, mode, t['Native VLAN'], po_proto.get((h, port), '') if port.startswith('Po') else '',
                     po_members.get((h, port), '') if port.startswith('Po') else '', po_flags.get((h, port), '') if port.startswith('Po') else ''])
    return rows, po_of


def allowed_vlan_info(ctx, trunk_rows, po_of):
    tr = {(r[0], r[1]): r for r in trunk_rows}
    rows = []
    for n in ctx.nbrs:
        h, lp = n['Hostname'], n['Local port']
        lpo = po_of.get((h, lp), '')
        lt = tr.get((h, lp)) or (tr.get((h, lpo)) if lpo else None)
        rh = ctx.names_lower.get((n['Neighbour'] or '').lower())
        rp = n['Neighbour port']
        rpo = po_of.get((rh, rp), '') if rh else ''
        rt = (tr.get((rh, rp)) or (tr.get((rh, rpo)) if rpo else None)) if rh else None
        la = lt[2] if lt else ''
        ra = rt[2] if rt else ''
        if not lt and not rt:
            res, short, diff = 'Both blank (no trunk info for either side)', '', ''
        elif not lt or not rt:
            res, short, diff = 'Missing trunk info on one side', la or ra, 'Unable to diff (missing side)'
        else:
            a, b = set(_vlan_list(la)), set(_vlan_list(ra))
            full = set(range(1, 4095))
            if a == b:
                res, diff = 'Match', ''
            elif a >= full - {1002, 1003, 1004, 1005} and b < a:
                res, diff = 'Mismatch (one side allows all)', 'Remote is subset of Local (Local=all)'
            elif b >= full - {1002, 1003, 1004, 1005} and a < b:
                res, diff = 'Mismatch (one side allows all)', 'Local is subset of Remote (Remote=all)'
            else:
                res = 'Mismatch'
                parts = []
                if b - a:
                    parts.append('Remote-only: %s' % _vlan_ranges(b - a))
                if a - b:
                    parts.append('Local-only: %s' % _vlan_ranges(a - b))
                diff = '; '.join(parts)
            short = la if len(a) <= len(b) else ra
        rows.append([h, lp, lpo, la, ra, rpo, rp, n['Neighbour'], n.get('Mgmt IP') or '', _plat(n.get('Platform') or ''), res, short, diff,
                     lt[5] if lt else '', lt[6] if lt else '', lt[7] if lt else '', rt[5] if rt else '', rt[6] if rt else '', rt[7] if rt else ''])
    return rows


def vlan_pivot(ctx) -> Sheet:
    counts = collections.defaultdict(collections.Counter)
    keys = set()
    for r in ctx.ifs:
        v = r['VLAN']
        v = int(v) if str(v).isdigit() else (str(v) or 'blank')
        counts[r['Hostname']][v] += 1
        keys.add(v)
    nums = sorted(k for k in keys if isinstance(k, int))
    txt = sorted(k for k in keys if not isinstance(k, int))
    cols = nums + txt
    rows = []
    for d in ctx.devices:
        c = counts.get(d.hostname)
        if not c:
            continue
        rows.append([d.hostname] + [c.get(k) or None for k in cols] + [sum(c.values())])
    sh = _sheet('VLAN Pivot', rows, headers=['Hostname'] + cols + ['Grand Total'])
    sh.widths = {'A': 34}
    return sh


def vlan_inconsistencies(ctx):
    names = collections.defaultdict(collections.Counter)
    for r in ctx.vlans:
        names[int(r['VLAN']) if str(r['VLAN']).isdigit() else r['VLAN']][r['Name'] or ''] += 1
    rows = []
    for v in sorted(names, key=lambda x: (not isinstance(x, int), x)):
        c = names[v]
        if len(c) < 2:
            continue
        for i, (n, k) in enumerate(sorted(c.items(), key=lambda kv: -kv[1])):
            rows.append([v if i == 0 else None, n, k])
    return rows


def networks(ctx, per_vlan) -> Sheet:
    nets = collections.OrderedDict()
    arp_by_net = collections.Counter()
    for r in ctx.arp:
        arp_by_net[r['IP address']] += 0
    for d in ctx.devices:
        h = d.hostname
        for v, ip, mask, sec, desc, helper in ctx.svis(h):
            net = network_of(ip, mask)
            if not net or str(v).lower().startswith(('lo', 'mgmt', 'nu')):
                continue
            key = (net, mask)
            e = nets.setdefault(key, {'vlan': v, 'name': ctx.vlan_name(h, v) or desc, 'dhcp': False, 'hosts': set(), 'zone': ctx.zone(h)[0]})
            e['dhcp'] |= helper
            e['hosts'].add(h)
    ips = [r['IP address'] for r in ctx.arp]
    rows = []
    for (net, mask), e in sorted(nets.items(), key=lambda kv: (int(kv[1]['vlan']) if str(kv[1]['vlan']).isdigit() else 99999, kv[0][0])):
        try:
            n = ipaddress.IPv4Network('%s/%s' % (net, mask))
        except ValueError:
            continue
        seen = len({ip for ip in ips if _in(ip, n)})
        usable = max(n.num_addresses - 2, 1)
        need = math.ceil(max(seen, 1) * 1.4) + 2
        plen = max(8, 32 - math.ceil(math.log2(max(need, 4))))
        prop = '%s/%d' % (ipaddress.IPv4Network('%s/%d' % (net, plen), strict=False).network_address, plen) if seen else ''
        rows.append([e['zone'], int(e['vlan']) if str(e['vlan']).isdigit() else e['vlan'], e['name'], net, mask, seen or None,
                     'Y' if e['dhcp'] else None, None, None, usable, (seen / usable) if seen else None, prop])
    sh = Sheet('Networks', widths=SPEC['Networks']['widths'])
    sh.grid = [['Site VLANs', '', '', '', '', '', '', '', '', '', '', '', '', 'Networks built %s - %d network rows' % (ctx.now[:16], len(rows))],
               SPEC['Networks']['headers'][:12]] + rows
    sh.header_row = 2
    sh.marks = {1: 'title', 2: 'header'}
    return sh


def _in(ip, net):
    try:
        return ipaddress.IPv4Address(ip) in net
    except ValueError:
        return False


def ip_routes(ctx):
    rows = []
    for d in ctx.devices:
        for dest, mask, nh, name in ctx.cfg[d.hostname].static_routes:
            rows.append([d.hostname, dest, mask, nh, name])
    return rows


def hw_info(ctx):
    return [[r['Hostname'], r['Name'], r['Description'], r['PID'], r['Serial']] for r in ctx.inv]


def lldp_info(ctx):
    rows = []
    for d in ctx.devices:
        for r in P.ntc(d, 'show lldp neighbors detail'):
            lp = P.short_if(r.get('local_interface', ''))
            parts = re.split(r'/', lp)
            rows.append([d.hostname, lp, r.get('chassis_id', ''), r.get('neighbor_port_id', ''), r.get('neighbor_interface', ''),
                         P.neighbour_name(r.get('neighbor_name', '')), (r.get('neighbor_description') or '').replace('\n', ' ')[:250],
                         r.get('mgmt_address', ''), r.get('serial', ''), r.get('manufacturer', ''), r.get('platform', '')] +
                        [(_num(p) if i else p) for i, p in enumerate(parts[:3])])
    return rows


def cdp_host(ctx, cdp):
    seen = collections.OrderedDict()
    for h, lp, rp, rh, rip, plat in cdp:
        e = seen.setdefault(rh, {'ip': collections.Counter(), 'plat': plat, 'by': []})
        if rip:
            e['ip'][rip] += 1
        e['by'].append(h)
    rows = []
    for rh, e in sorted(seen.items(), key=lambda kv: kv[0].upper()):
        ip, n = (e['ip'].most_common(1)[0] if e['ip'] else ('', 0))
        by = e['by'][0] + ((' (+%d agree)' % (n - 1)) if n > 1 else '')
        d = ctx.by.get(rh)
        rows.append([rh, ip, e['plat'], d.captured if d else '', by])
    return rows


AP_EXTRA = ['Policy Tag', 'Site Tag', 'RF Tag', 'Primary Controller', 'Secondary Controller', 'Tertiary Controller', 'AP Uplink', 'Clients', 'WLC']


def ap_sheets(ctx):
    """AP Info from the WLC captures, with each AP's switch and port from the switches' CDP (or the WLC's AP CDP)"""
    # the switch side: which switch port each AP is on, by AP name (from captured switches' CDP)
    sw_of = {}
    for (h, port), c in ctx.cdp_on.items():
        if AP_PLATFORM.match(c.get('platform', '')):
            sw_of.setdefault(c['host'].upper(), (h, port, c))
    def switch_side(name, wlc_sw='', wlc_port=''):
        hit = sw_of.get(name.upper())
        if hit:
            h, port, c = hit
        elif wlc_sw:
            h, port, c = ctx.names_lower.get(wlc_sw.lower(), wlc_sw), wlc_port, {}
        else:
            return '', '', '', '', ''
        r = next((x for x in ctx.ifs_by.get(h, []) if x['Port'] == port), {})
        return h, port, ctx.dev.get(h, {}).get('SNMP location') or '', r.get('Speed', ''), r.get('Duplex', '')
    aps, models, slow = [], collections.Counter(), []
    seen = set()
    for d in ctx.wlcs:
        for a in W.ap_inventory(d):
            if a['name'].upper() in seen:
                continue
            seen.add(a['name'].upper())
            sw, port, idf, sw_speed, sw_duplex = switch_side(a['name'], a.get('cdp_switch', ''), a.get('cdp_port', ''))
            aps.append([a['name'], a.get('mac', ''), a.get('ip', ''), a.get('location', ''), a.get('version', ''), a.get('image', ''),
                        a.get('model', ''), '', sw, port, idf, a.get('ap_speed', ''), '', '', a.get('serial', ''),
                        a.get('ip_config', ''), a.get('static_ip', ''), sw_speed, sw_duplex,
                        a.get('group', ''), a.get('site_tag', ''), a.get('rf_tag', ''), a.get('primary', ''), a.get('secondary', ''),
                        a.get('tertiary', ''), ('%s %s %s' % (a.get('ap_status', ''), a.get('ap_speed', ''), a.get('ap_duplex', ''))).strip(),
                        a.get('clients', 0), a.get('wlc', '')])
    # APs the switches see that no captured WLC lists
    for name, (h, port, c) in sorted(sw_of.items()):
        if name in seen:
            continue
        r = next((x for x in ctx.ifs_by.get(h, []) if x['Port'] == port), {})
        ver = re.search(r'Version\s+([\w.()-]+)', c.get('version', '') or '')
        aps.append([c['host'], '', c.get('ip', ''), '', ver.group(1).rstrip(',') if ver else '', '', c['platform'], '', h, port,
                    ctx.dev.get(h, {}).get('SNMP location') or '', '', '', '', '', '', '', r.get('Speed', ''), r.get('Duplex', '')] + [''] * 8 + ['(switch CDP only)'])
    for a in aps:
        models[a[6]] += 1
        speed100 = str(a[17]).endswith('100') or str(a[11]) == '100'
        if speed100:
            slow.append([a[0], a[8], a[9], a[17] or ('AP %s Mbps' % a[11])])
    src = ('From %s (WLC)%s.' % (', '.join(d.hostname for d in ctx.wlcs), ' and the switches\' CDP' if sw_of else '')) if ctx.wlcs \
        else 'From the switches\' CDP neighbours (no WLC data in this capture set).'
    rep = Sheet('AP report', widths=SPEC['AP report']['widths'])
    rep.grid = [['AP Report'], [src],
                ['Table 1: AP (MAC-style) Count'], ['Rule', 'Count'],
                ["Cisco AP Name starts with 'AP' AND does NOT contain 'WAP'", sum(1 for a in aps if a[0].upper().startswith('AP') and 'WAP' not in a[0].upper())],
                [], [], ['Table 2: APs Running at 100'], ['Count', len(slow)], [], ['Cisco AP Name', 'Switch', 'Switch Int', 'Switch Speed']] + slow
    rep.grid += [[], [], ['Table 3: AP Model Counts'], ['AP Model', 'Count']] + [[m, n] for m, n in models.most_common()]
    rep.header_row = None
    rep.marks = {1: 'title', 2: 'sub', 3: 'section', 4: 'header', 8: 'section', 9: 'header', 11: 'header'}
    r3 = 11 + len(slow) + 3
    rep.marks[r3] = 'section'
    rep.marks[r3 + 1] = 'header'
    rep.autofilter = False
    return aps, rep


def wlc_neighbours(ctx):
    rows = []
    for d in ctx.wlcs:
        for r in P.ntc(d, 'show cdp neighbors detail'):
            rows.append([d.hostname, P.short_if(r.get('local_interface', '')), P.neighbour_name(r.get('neighbor_name') or r.get('chassis_id', '')),
                         P.short_if(r.get('neighbor_interface', '')), r.get('mgmt_address') or r.get('interface_ip') or '', _plat(r.get('platform', '')),
                         ', '.join(os.path.basename(f) for f in d.files)])
    return rows


def pdu_info(ctx):
    rows = []
    per_sw = collections.Counter()
    for (h, port), macs in ctx.port_macs.items():
        for m in macs:
            org = oui(m)
            if any(v.lower() in org.lower() for v in PDU_VENDORS):
                rows.append(['', '', '', ctx.ip_of_mac.get(_mac_dot(m), ''), _mac_colon(m), h, port, ctx.dev.get(h, {}).get('SNMP location') or '',
                             '', 'IP from ARP Table by MAC' if ctx.ip_of_mac.get(_mac_dot(m)) else 'MAC only', ''])
                per_sw[h] += 1
    rows.sort(key=lambda r: (r[5].upper(), P.if_key(r[6])))
    side = sorted(per_sw.items())
    for i, (h, n) in enumerate(side):
        extra = [h, n, 0, n]
        if i < len(rows):
            rows[i] += extra
        else:
            rows.append([''] * 11 + extra)
    return rows


def uplink_info(ctx, trunk_rows, cdp):
    tr = {(r[0], r[1]): r for r in trunk_rows}
    conn = collections.Counter(r[0] for r in cdp)
    tiers = _tiers(ctx)
    rows = []
    for i, (h, lp, rp, rh, rip, plat) in enumerate(cdp, 1):
        if AP_PLATFORM.match(plat) or not re.match(r'(WS-|C9|N\dK|1783-|IE-|MS\d|C3|C2|C1|ISR|ASR)', plat):
            continue
        t = tr.get((h, lp))
        r = next((x for x in ctx.ifs_by.get(h, []) if x['Port'] == lp), {})
        th, tr_ = tiers.get(h, 9), tiers.get(ctx.names_lower.get(rh.lower(), ''), 9)
        direction = 'up' if tr_ < th else ('down' if tr_ > th else 'across')
        rows.append([h, lp, rp, rh, rip, plat, t[2] if t else '', '' if t else r.get('VLAN', ''), 'trunk' if t else 'access',
                     'int_%03d' % i, r.get('Type', ''), t[3] if t else '', direction, conn[h]])
    return rows


def _tiers(ctx):
    """distance from the STP root bridge of the most VLANs (the core) through CDP links"""
    score = collections.Counter()
    t = ctx.T.get('STP roots')
    if t:
        ci = {c: i for i, c in enumerate(t.columns)}
        for r in t.rows:
            if str(r[ci['Is root']]).lower() == 'yes':
                score[r[ci['Hostname']]] += 1
    adj = collections.defaultdict(set)
    for n in ctx.nbrs:
        b = ctx.names_lower.get((n['Neighbour'] or '').lower())
        if b:
            adj[n['Hostname']].add(b)
            adj[b].add(n['Hostname'])
    tiers = {}
    for root in sorted(ctx.by, key=lambda h: (-score[h], -len(adj[h]))):
        if root in tiers:
            continue
        tiers[root] = 0
        q = [root]
        for x in q:
            for y in adj[x]:
                if y not in tiers:
                    tiers[y] = tiers[x] + 1
                    q.append(y)
    return tiers


def stack_links(ctx):
    rows = []
    for d in ctx.devices:
        cfg = ctx.cfg[d.hostname]
        links = collections.defaultdict(list)
        for name, i in cfg.interfaces.items():
            if i.svl:
                links[('VSS' if cfg.vss else 'SVL', i.svl_link)].append(name)
            if i.dad:
                links[('DAD', '')].append(name)
        for (kind, link), ports in sorted(links.items()):
            m1 = [p for p in ports if _member_of(p) == 1]
            m2 = [p for p in ports if _member_of(p) != 1]
            for a, b in zip(m1 + [''] * len(m2), m2 + [''] * len(m1)):
                if a or b:
                    rows.append([d.hostname, kind, link, a, b, ', '.join(os.path.basename(f) for f in d.files)])
    return rows


def zone_check(ctx):
    rows = []
    for n in ctx.nbrs:
        h = n['Hostname']
        z_sw = ctx.zone(h)[0]
        rh = n['Neighbour']
        if not rh:
            continue
        cap = ctx.names_lower.get(rh.lower())
        if cap:
            z, reason, managed = ctx.zone(cap)
        else:
            z = 'IT' if ctx.it_re.match(rh) else 'OT'
            reason = 'IT - standard IT hostname' if z == 'IT' else (
                'OT - standard OT hostname' if ctx.ot_re and ctx.ot_re.match(rh) else 'OT - hostname (non-standard name)')
            managed = 'IT-managed' if z == 'IT' else 'Plant-owned'
        if z != z_sw:
            rows.append([rh, n.get('Mgmt IP') or '', z, reason, managed, h, z_sw,
                         '%s device L2-attached to %s switch' % (z, z_sw)])
    return rows


def equipment(ctx, ds_rows):
    groups = collections.OrderedDict()
    for d in ctx.devices:
        loc = ctx.dev.get(d.hostname, {}).get('SNMP location') or 'Location not known'
        groups.setdefault(loc, []).append(d.hostname)
    hdr = SPEC['Equipment']['headers']
    grid = [hdr]
    marks = {1: 'header'}
    for loc, hosts in groups.items():
        grid.append(['!', loc] + [''] * 10 + ['!'])
        marks[len(grid)] = 'section'
        grid.append(['!'] + hdr[1:11] + ['', '!'] + hdr[13:])
        marks[len(grid)] = 'header'
        for h in hosts:
            ip, *_ = ctx.mgmt[h]
            iface = next((('VLAN %s' % v) if str(v).isdigit() else v for v, sip, mask, sec, desc, helper in ctx.svis(h) if sip == ip), '')
            zone = ctx.zone(h)[0]
            role = '%s %s' % (zone, {'Core': 'Core Switch', 'Distribution': 'Distro Switch', 'Access': 'Access Switch', 'Server': 'Server Switch',
                                     'Other': 'Switch'}.get(ctx.role(h), ctx.role(h)))
            pid = ctx.members[h][0].get('pid', '')
            grid.append(['!', h, pid, role, loc if loc != 'Location not known' else '', iface, ip, '', '', '', '', '', '', '', '', ''])
        grid.append(['!'])
    return grid, marks


def neet_final_checks(ctx, built, issues) -> Sheet:
    checks = []
    required = ['IP Info', 'Networks', 'Devices and Serials', 'Interface Info', 'CDP Info', 'Trunk Info', 'MAC Table', 'ARP Table']
    for name in ORDER:
        sh = built.get(name)
        if sh is None:
            continue
        n = len(sh.rows) if sh.header_row else len(sh.grid)
        kind = 'Required Sheet' if name in required else 'Optional Sheet'
        if n:
            checks.append(['OK', kind, name, 'Populated', 'Rows found: %d' % n, ''])
        elif sh.note:
            checks.append(['INFO', kind, name, 'No data', sh.note, 'No action needed unless this data is expected for the site.'])
        else:
            checks.append(['WARN' if name in required else 'INFO', kind, name, 'Empty', 'No rows.', 'Check the captures for this sheet\'s commands.'])
    for check, n, sheet in issues:
        if check == 'Devices captured':
            continue
        res = 'OK' if not n else 'WARN'
        checks.append([res, 'Capture / network check', check, 'Count %s' % n, 'See %s.' % sheet,
                       '' if not n else 'Review the rows on %s.' % sheet])
    cnt = collections.Counter(c[0] for c in checks)
    overall = 'FAIL - fix before sending' if cnt['FAIL'] else ('WARN - review recommended' if cnt['WARN'] else 'OK')
    sh = Sheet('NEET Final Checks', tab=SPEC['NEET Final Checks']['tab'], widths=SPEC['NEET Final Checks']['widths'])
    sh.grid = [['Final Workbook Health Check'], ['Run Time', ctx.now], [], ['Summary'], ['FAIL', cnt['FAIL']], ['WARN', cnt['WARN']],
               ['INFO', cnt['INFO']], ['OK', cnt['OK']], [], ['Overall Result', overall], [],
               ['Result', 'Check Area', 'Item', 'Status', 'Details', 'Recommended Action', 'Timestamp']]
    for c in checks:
        sh.grid.append(c + [ctx.now])
    sh.header_row = 12
    sh.freeze = 'A13'
    sh.marks = {1: 'title', 4: 'section', 10: 'kpi', 12: 'header'}
    col = {'OK': 'FFC6EFCE', 'WARN': 'FFFFEB9C', 'FAIL': 'FFFFC7CE', 'INFO': 'FFDDEBF7'}
    for i, c in enumerate(checks, 13):
        sh.fills[(i, 1)] = col[c[0]]
    for i, k in enumerate(('FAIL', 'WARN', 'INFO', 'OK'), 5):
        sh.fills[(i, 1)] = col[k]
    return sh


def observations(ctx, built, issues) -> Sheet:
    items = []
    def add(title, sev, sheet, lines):
        items.append((title, sev, sheet, lines))
    nc = not_captured(ctx)
    short = [d.hostname for d in ctx.devices if any(c.status == 'failed' for c in d.commands)]
    add('Missing captures', 'High - OneNet and Site', 'Capture Audit',
        ['%d network neighbour(s) seen in CDP/LLDP with no capture.' % len(nc)] + (['Collector failed on: %s' % ', '.join(short)] if short else []))
    sp = built['SPOF'].rows
    add('Down links or SPOF', 'High - OneNet and Site', 'SPOF', ['%d port-channel(s) with a member down or only one member.' % len(sp)])
    add('Devices missing from tools', 'High - OneNet and Site', 'Devices not in Tools',
        ['%d neighbour link(s) to devices with no capture.' % len(built['Devices not in Tools'].rows)])
    noloc = [r[0] for r in built['Devices and Serials'].rows if not r[1]]
    add('Devices with no location', 'High - Site', 'Devices and Serials', ['%d device(s) with no Location.' % len(noloc)])
    iss = {c: n for c, n, s in issues}
    add('Critical config alerts', 'High - OneNet and Site', 'Interface Info',
        ['Err-disabled ports: %s' % iss.get('Err-disabled ports', 0), 'Half-duplex ports: %s' % iss.get('Half-duplex ports', 0),
         'Ports with CRC errors: %s' % iss.get('Ports with CRC errors', 0)])
    add('Multiple MAC interfaces', 'High - OneNet and Site', 'Filtered Multi MAC Interfaces',
        ['%d access port(s) with more than one MAC and no CDP/LLDP neighbour - possible unmanaged switch or hub.' % len(built['Filtered Multi MAC Interfaces'].rows)])
    add('Trunk mismatches', 'Medium - OneNet', 'Allowed VLAN Info',
        ['%d trunk link(s) with different allowed VLANs at each end.' % sum(1 for r in built['Allowed VLAN Info'].rows if r[10] == 'Mismatch'),
         'Native VLAN mismatches: %s' % iss.get('Native VLAN mismatches on links', 0)])
    add('VLAN name inconsistencies', 'Low - OneNet', 'VLAN Inconsistencies', ['%s VLAN(s) with different names.' % iss.get('VLANs with different names', 0)])
    hw = built['HW IP Validation']
    fails = sum(1 for r in hw.rows if len(r) > 5 and r[5] == 'FAIL')
    add('Management IP', 'Medium - Site', 'HW IP Validation', ['%d device(s) not on the VLAN %s management SVI.' % (fails, ctx.S['mgmt_vlan'])])
    sh = Sheet('Observations', tab=SPEC['Observations']['tab'], widths={'A': 90, 'B': 28})
    sh.grid = [["Observation list - items that need site attention or assistance (not exhaustive).  Back to Index"],
               ["Each 'See' links to the evidence. Written by Site Book from the captures; add your own notes under each heading."], []]
    sh.marks = {1: 'title', 2: 'sub'}
    sh.links[(1, 1)] = 'Index'
    for title, sev, sheet, lines in items:
        sh.grid.append([title, sev])
        sh.marks[len(sh.grid)] = 'section'
        sh.grid.append(['See: %s' % sheet])
        sh.links[(len(sh.grid), 1)] = sheet
        for l in lines:
            sh.grid.append(['  ' + l])
        sh.grid += [[], []]
    sh.header_row = None
    sh.autofilter = False
    return sh


def site_summary(ctx, built, ds_rows, kpi) -> Sheet:
    sh = Sheet('Site Summary Report', tab=SPEC['Site Summary Report']['tab'], widths={'A': 40, 'B': 16, 'C': 18, 'D': 18, 'E': 18, 'F': 14, 'G': 14, 'H': 70})
    g = [['Site Summary Report'], ['Workbook: %s' % ctx.site], ['Generated: %s' % ctx.now], [], ['Executive KPIs']]
    m = {1: 'title', 2: 'sub', 3: 'sub', 5: 'section'}
    for label, value, note in kpi['rows']:
        g.append([label, value, note])
    g.append([])
    g.append(['Network Device Role Totals - Current vs Proposed'])
    m[len(g)] = 'section'
    g.append(['Role / Class', 'Current Physical', 'Current Logical / Stack', 'Proposed Physical', 'Proposed Logical / Stack', 'Delta Physical', 'Delta Logical', 'Notes'])
    m[len(g)] = 'header'
    for label, phys, logi, note in kpi['roles']:
        g.append([label, phys, logi, phys, logi, 0, 0, note])
    g.append([])
    g.append(['Network Device Source Breakdown'])
    m[len(g)] = 'section'
    g.append(['Source', 'Unique Device Count'])
    m[len(g)] = 'header'
    g.append(['Devices and Serials', len(ds_rows)])
    g.append(['CDP remote supplement', len(not_captured(ctx))])
    g.append([])
    g.append(['SNMP Status Summary'])
    m[len(g)] = 'section'
    g.append(['SNMP String', 'Instance Count', 'Devices / Switches', 'Status'])
    m[len(g)] = 'header'
    snmp = built['SNMP Status'].rows
    for r in snmp:
        g.append(list(r) + ['Review' if r[0] == 'NOT FOUND' else ('Consistent' if len(snmp) == 1 else 'Inconsistent')])
    g.append([])
    g.append(['Subnets per /16 - All Site Networks'])
    m[len(g)] = 'section'
    g.append(['/16 Bucket', 'Subnet Count'])
    m[len(g)] = 'header'
    for b, n in sorted(kpi['buckets'].items(), key=lambda kv: [int(x) for x in kv[0].split('/')[0].split('.')]):
        g.append([b, n])
    sh.grid = g
    sh.marks = m
    sh.header_row = None
    sh.autofilter = False
    sh.freeze = 'A5'
    return sh


NON_SWITCH = ('WLC', 'Firewall', 'Router', 'Console')


def kpis(ctx, built, ds_rows, mac_rows, arp_rows):
    logical = len(ctx.devices)
    phys = len(ds_rows)
    sw_logical = sum(1 for d in ctx.devices if ctx.role(d.hostname) not in NON_SWITCH)
    sw_phys = sum(len(ctx.members[d.hostname]) for d in ctx.devices if ctx.role(d.hostname) not in NON_SWITCH)
    roles = collections.Counter()
    roles_l = collections.Counter()
    zone_p = collections.Counter()
    zone_l = collections.Counter()
    for d in ctx.devices:
        r = ctx.role(d.hostname)
        z = ctx.zone(d.hostname)[0]
        n = len(ctx.members[d.hostname])
        roles[r] += n
        roles_l[r] += 1
        if r not in NON_SWITCH:
            zone_p[z] += n
            zone_l[z] += 1
    aps = built['AP Info'].rows
    pdus = {r[4] for r in built['PDU Info'].rows if len(r) > 4 and r[4]}
    net_ouis = ('Cisco', 'Rockwell', 'Juniper', 'Arista', 'Hewlett', 'Aruba', 'Fortinet')
    macs = {r[2] for r in mac_rows if r[7] and not any(o in r[7] for o in net_ouis)} | {r[2] for r in mac_rows if not r[7]}
    ips = {r[1] for r in arp_rows if r[1]}
    l3 = {r[2] for r in arp_rows if r[2]}
    nets = built['Networks'].rows
    it = sum(1 for r in nets if r[0] == 'IT')
    ot = sum(1 for r in nets if r[0] == 'OT')
    rfc = sum(1 for r in nets if is_private(r[3]))
    buckets = collections.Counter()
    for r in nets:
        o = r[3].split('.')
        if len(o) == 4:
            buckets['%s.%s.0.0/16' % (o[0], o[1])] += 1
    vlans = {r[1] for r in nets}
    snmp = built['SNMP Status'].rows
    rows = [
        ('Managed infrastructure devices', phys, 'Switching + WLC + Firewall + Console in the captures. APs and PDUs are reported separately.'),
        ('Managed switching hardware', sw_phys, 'Physical switch members/chassis, including stack members.'),
        ('Logical switch groups / stacks', sw_logical, 'Stack members deduped to their base hostname.'),
        ('Core switching', roles['Core'], 'Hostname SWC###.'),
        ('Distribution switching', roles['Distribution'], 'Hostname SWD###.'),
        ('Access switching', roles['Access'], 'Hostname SWA###.'),
        ('Server switching', roles['Server'], 'Hostname SWS###.'),
        ('IT switch hardware', zone_p['IT'], 'IT-owned switch hardware (standard IT hostname).'),
        ('OT switch hardware', zone_p['OT'], 'OT-owned switch hardware (everything else).'),
        ('Wireless controllers', roles['WLC'], 'WLC role/hostname/PID (9800, AireOS).' if roles['WLC'] else 'No WLC captures in this set.'),
        ('Access points', len(aps), 'From the WLC captures and the switches\' CDP neighbours.'),
        ('Firewalls', 0, 'No firewall captures in this set.'),
        ('Console / OOB devices', roles['Console'], 'CON### hostname.'),
        ('PDUs', len(pdus), 'MACs from PDU vendors (APC, Raritan, Eaton, Vertiv...) seen on switch ports.'),
        ('SNMP strings', sum(1 for r in snmp if r[0] != 'NOT FOUND'), 'Distinct snmp-server location strings.'),
        ('SNMP NOT FOUND', sum(r[1] for r in snmp if r[0] == 'NOT FOUND'), 'Devices with no snmp-server location in the config.'),
        ('Observed endpoint MACs', len(macs), 'MAC tables, network vendors (Cisco, Rockwell...) removed.'),
        ('Observed endpoint IPs', len(ips), 'Unique ARP IPs.'),
        ('L2-only observed devices', len(macs - l3), 'MAC seen without an ARP entry.'),
        ('L3 observed devices', len(l3), 'MAC with an ARP entry.'),
        ('Subnets in use', len(nets), 'Networks sheet.'),
        ('IT subnets', it, 'Networks sheet IT/OT split.'),
        ('OT subnets', ot, 'Networks sheet IT/OT split.'),
        ('Advertised networks', 0, 'No BGP advertised-routes output in the captures.'),
        ('RFC1918 subnets', rfc, 'Private ranges only.'),
        ('Distinct /16s touched', len(buckets), 'Distinct /16 buckets across the site networks.'),
        ('VLANs', len(vlans), 'Unique VLAN IDs on the Networks sheet.'),
    ]
    role_rows = [
        ('Managed infrastructure', phys, logical, 'Devices and Serials (physical) vs captured devices (logical).'),
        ('Managed switching', sw_phys, sw_logical, 'All switch hardware vs logical switch groups.'),
        ('Core switching', roles['Core'], roles_l['Core'], 'SWC/core switching.'),
        ('Distribution switching', roles['Distribution'], roles_l['Distribution'], 'SWD/distribution switching.'),
        ('Access switching', roles['Access'], roles_l['Access'], 'SWA/access switching; logical count dedupes stack members.'),
        ('Server switching', roles['Server'], roles_l['Server'], 'SWS/server switching.'),
        ('Other / non-standard names', roles['Other'], roles_l['Other'], 'Hostnames outside the SWC/SWD/SWA/SWS standard.'),
        ('IT switch hardware', zone_p['IT'], zone_l['IT'], 'Standard IT hostnames.'),
        ('OT switch hardware', zone_p['OT'], zone_l['OT'], 'Everything else.'),
        ('Wireless controllers', roles['WLC'], roles_l['WLC'], 'WLC/controllers.'),
        ('Firewalls / Security', 0, 0, 'No firewall captures.'),
        ('Console / OOB', roles['Console'], roles_l['Console'], 'CON### hostname.'),
        ('Access points', len(aps), len(aps), 'From CDP.'),
    ]
    wf = {'Managed Infrastructure Devices': phys, 'Managed Switching Hardware': sw_phys, 'Logical Switch Groups': sw_logical,
          'Core Switches': roles['Core'], 'Distribution Switches': roles['Distribution'], 'Access Switches': roles['Access'],
          'Server Switches': roles['Server'], 'WLC': roles['WLC'], 'Access Points': len(aps), 'IT Switches': zone_p['IT'], 'OT Switches': zone_p['OT'],
          'Firewalls': 0, 'Console Devices': roles['Console'], 'PDUs': len(pdus), 'Observed Endpoint MACs': len(macs),
          'Observed Endpoint IPs': len(ips), 'L2 Only Devices': len(macs - l3), 'L3 Devices': len(l3), 'Subnets In Use': len(nets),
          'IT Subnets': it, 'OT Subnets': ot, 'Advertised Networks': 0, 'RFC1918 Subnets': rfc, 'Distinct /16 Buckets': len(buckets),
          'VLANs': len(vlans)}
    return {'rows': rows, 'roles': role_rows, 'buckets': buckets, 'workfront': wf}


def workfront(ctx, kpi) -> Sheet:
    hdr = SPEC['Workfront Import']['headers']
    wf = kpi['workfront']
    vals = []
    for h in hdr:
        if h == 'Source Workbook':
            vals.append(ctx.site)
        elif h == 'Generated Date':
            vals.append(ctx.now[:10])
        elif h.startswith('Proposed '):
            key = {'Proposed Managed Infrastructure': 'Managed Infrastructure Devices', 'Proposed Switching': 'Managed Switching Hardware',
                   'Proposed Logical Switch Groups': 'Logical Switch Groups', 'Proposed Access Switching': 'Access Switches',
                   'Proposed IT Switches': 'IT Switches', 'Proposed OT Switches': 'OT Switches', 'Proposed Access Points': 'Access Points',
                   'Proposed WLC': 'WLC'}.get(h)
            vals.append(wf.get(key, '') if key else '')
        else:
            vals.append(wf.get(h, ''))
    sh = Sheet('Workfront Import', widths=SPEC['Workfront Import']['widths'])
    sh.grid = [['Adobe Workfront Import Row'], ['Copy row 5 headers and row 6 values to CSV/XLSX, or import this sheet directly if your Workfront import accepts it.'],
               ['Suggested Workfront process: Export this sheet as CSV or XLSX > Workfront > Import Data.'], [], hdr, vals]
    sh.header_row = 5
    sh.marks = {1: 'title', 2: 'sub', 3: 'sub', 5: 'header'}
    sh.autofilter = False
    return sh


def _copy_static(name, rows) -> Sheet:
    sh = _sheet(name, rows)
    sh.autofilter = False
    return sh


# ======================================================================================== assemble
def build_book(devices, T, site='', source='', captured='', settings=None, previous=None, progress=None) -> dict:
    def step(msg, pct):
        if progress:
            progress(msg, pct)
    ctx = Ctx(devices, T, site, source, captured, settings, previous)
    if True:
        built = {}
        step('Site book sheets: inventory', 10)
        ds_rows = devices_and_serials(ctx)
        cdp = cdp_rows(ctx)
        ecs = etherchannels(ctx)
        step('Site book sheets: interfaces', 30)
        info, enh, summ, netdia, multi, fmulti, ifsum = interface_sheets(ctx)
        step('Site book sheets: MAC and ARP', 50)
        mac_rows, arp_rows, per_vlan = mac_tables(ctx)
        trunk_rows, po_of = trunk_info(ctx, ecs)
        ipinfo, secondary, private = addressing(ctx)
        step('Site book sheets: checks', 70)
        aps, ap_rep = ap_sheets(ctx)

        built['Capture Summary'] = capture_summary(ctx)
        built['Capture Audit'] = capture_audit(ctx)
        built['HW IP Validation'] = hw_ip_validation(ctx, ds_rows)
        built['CDP Changes'] = cdp_changes(ctx, cdp)
        built['Devices not in Tools'] = devices_not_in_tools(ctx)
        built['EoL Devices'] = eol_devices(ctx, ds_rows)
        built['SPOF'] = spof(ctx, ecs)
        built['Stack_Member_Summary'] = stack_member_summary(ctx, ifsum)
        built['SNMP Status'] = _sheet('SNMP Status', snmp_status(ctx, ds_rows))
        built['Secondary Addressing'] = _sheet('Secondary Addressing', secondary)
        built['Private IP'] = _sheet('Private IP', private)
        built['Filtered Multi MAC Interfaces'] = _sheet('Filtered Multi MAC Interfaces', fmulti)
        built['PTP Report'] = _placeholder('PTP Report', "Needs PTP output in the captures: 'show ptp clock', 'show ptp parent', 'show ptp port'.")
        built['PTP Ports'] = _placeholder('PTP Ports', "Needs 'show ptp port' (or 'show ptp brief') in the captures.")
        built['VLAN Inconsistencies'] = _sheet('VLAN Inconsistencies', vlan_inconsistencies(ctx))
        built['Devices and Serials'] = _sheet('Devices and Serials', ds_rows)
        built['HW Info'] = _sheet('HW Info', hw_info(ctx))
        eg, em = equipment(ctx, ds_rows)
        eq = Sheet('Equipment', grid=eg, header_row=1, marks=em, widths=SPEC['Equipment']['widths'], freeze='A2')
        built['Equipment'] = eq
        apsh = _sheet('AP Info', aps, headers=SPEC['AP Info']['headers'] + AP_EXTRA)
        if not ctx.wlcs:
            apsh.note = ('Filled from the switches\' CDP neighbours. MAC, location, image, group and serial need the WLC captures '
                         '(show ap config general, show ap summary).')
        elif not any(r[8] for r in aps):
            apsh.note = ("Switch / Switch Int / IDF need the access switches' captures or 'show ap cdp neighbors' on the WLC.")
        built['AP Info'] = apsh
        built['AP report'] = ap_rep
        built['PDU Info'] = _sheet('PDU Info', pdu_info(ctx))
        mac_set = collections.OrderedDict()
        for r in mac_rows:
            mac_set.setdefault(r[2], r[7])
        for r in arp_rows:
            if r[2]:
                mac_set.setdefault(r[2], r[11])
        built['OUI'] = _sheet('OUI', [[m, re.sub(r'[^0-9A-Fa-f]', '', m).upper(), o] for m, o in mac_set.items()])
        built['CDP Info'] = _sheet('CDP Info', cdp)
        built['CDP Host'] = _sheet('CDP Host', cdp_host(ctx, cdp))
        built['LLDP Info'] = _sheet('LLDP Info', lldp_info(ctx), headers=SPEC['LLDP Info']['headers'][:11] + ['Intf part 1', 'Intf part 2', 'Intf part 3'])
        built['UVEx Ports'] = _copy_static('UVEx Ports', [[], ['INSTRUCTIONS'],
                                            ['Download/export the latest UVEx port report and paste it into this sheet starting at A1.'],
                                            ['Required columns are: Device, IF Name, Admin Status, Oper Status, VLAN(s).'],
                                            ['The migration audit uses this sheet to validate live connected, disabled and notconnect ports.'],
                                            ['It is expected that pasting the UVEx export into A1 will overwrite these instructions.']])
        built['Interface Info'] = _sheet('Interface Info', info, headers=SPEC['Interface Info']['headers'] + ['CRC'])
        built['Interface Summary'] = _sheet('Interface Summary', summ)
        built['Enhanced Interface Info'] = _sheet('Enhanced Interface Info', enh)
        built['Etherchannel Summary'] = _ec_sheet('Etherchannel Summary', ecs)
        built['Trunk Info'] = _sheet('Trunk Info', trunk_rows)
        built['Allowed VLAN Info'] = _sheet('Allowed VLAN Info', allowed_vlan_info(ctx, trunk_rows, po_of))
        built['VLAN Pivot'] = vlan_pivot(ctx)
        built['Multi MAC'] = _sheet('Multi MAC', multi)
        built['MAC Table'] = _sheet('MAC Table', mac_rows)
        built['ARP Table'] = _sheet('ARP Table', arp_rows)
        built['Networks'] = networks(ctx, per_vlan)
        built['IP Info'] = _sheet('IP Info', ipinfo)
        built['IP Routes'] = _sheet('IP Routes', ip_routes(ctx))
        built['ADV BGP Routes'] = _placeholder('ADV BGP Routes', "Needs 'show ip bgp neighbors <peer> advertised-routes' from the BGP routers.")
        built['FW IP'] = _placeholder('FW IP', 'Needs the firewall captures (FortiGate: get system interface / show system interface).')
        built['FW ARP'] = _placeholder('FW ARP', 'Needs the firewall captures (FortiGate: get system arp).')
        built['WAN Circuits'] = _placeholder('WAN Circuits', 'Needs the Versa router captures.')
        built['Versa Info'] = _placeholder('Versa Info', 'Needs the Versa router captures.')
        built['File Capture Issues'] = file_capture_issues(ctx)
        built['Command Capture Details'] = command_capture_details(ctx)
        built['File Details'] = file_details(ctx)
        built['zz_Capture_Have'] = capture_have(ctx)
        built['Uplink Info'] = _sheet('Uplink Info', uplink_info(ctx, trunk_rows, cdp))
        built['Stack Links'] = _sheet('Stack Links', stack_links(ctx))
        wn = wlc_neighbours(ctx)
        built['WLC Neighbours'] = _sheet('WLC Neighbours', wn) if wn else _placeholder(
            'WLC Neighbours', "Needs a WLC capture with 'show cdp neighbors detail'.")
        built['FW Ports'] = _placeholder('FW Ports', 'Needs the firewall captures.')
        built['Device Replacement Map'] = _copy_static('Device Replacement Map', [[], ['INSTRUCTIONS'],
            ['Purpose:', 'Maps old/source devices to new/target switches for interface migration.'],
            ['Host:', 'Existing/source hostname. Must match Enhanced Interface Info and/or UVEx Ports.'],
            ['PID:', 'Existing/source model or PID.'], ['Location:', 'Existing cabinet/location reference.'],
            ['New Hostname:', 'Target switch hostname. Use ^ to repeat the previous non-blank New Hostname.'],
            ['New Model:', 'Target switch model. Use ^ to repeat the previous non-blank New Model.'],
            ['Migration Group:', 'Grouping label used for pooled or cabinet-level migrations.'],
            ['Mapping Mode:', 'Device, Group, Manual, NewOnly, Ignore. Blank is treated as Device.']])
        built['NETDIA Int Status'] = _sheet('NETDIA Int Status', netdia)
        built['Zone Check'] = _sheet('Zone Check', zone_check(ctx))

        step('Site book sheets: summary', 85)
        issues = T['_issues'].rows if '_issues' in T else []
        kpi = kpis(ctx, built, ds_rows, mac_rows, arp_rows)
        built['Workfront Import'] = workfront(ctx, kpi)
        built['Observations'] = observations(ctx, built, issues)
        built['NEET Final Checks'] = neet_final_checks(ctx, built, issues)
        built['Site Summary Report'] = site_summary(ctx, built, ds_rows, kpi)
        built['Index'] = index_sheet(ctx, built)

        built['DNS'] = dns_sheet([], "Not run. Tick 'DNS lookup and 2 x ping' on New site book (your Mac must be on the site network), "
                                     "or use --dns with sitebook_cli.py.")
        order = list(ORDER)
        order.insert(order.index('IP Routes') + 1, 'DNS')
        book = collections.OrderedDict((n, built[n]) for n in order if n in built)
        for n in EXTRA:
            t = T.get(n)
            if t is not None:
                sh = Sheet(n, grid=[list(t.columns)] + [list(r) for r in t.rows], header_row=1, freeze='A2', tab='FF7F7F7F', note=t.note or '')
                book[n] = sh
        snap = {'date': ctx.now, 'name': site,
                'devices': {r[0]: dict(zip(SPEC['Devices and Serials']['headers'], r)) for r in ds_rows},
                'cdp': cdp,
                'commands': {d.hostname: sorted({canonical(c.text) for c in d.commands if c.status in ('ok', 'invalid', 'disabled', 'empty')})
                             for d in ctx.devices}}
        return {'sheets': book, 'snapshot': snap, 'kpi': kpi}
