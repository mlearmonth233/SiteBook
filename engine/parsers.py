"""Turn captured command output into records.

ntc-templates (TextFSM) does most of the work. Its IOS templates also read IOS-XE; where it has no template
(or picks the wrong one and returns nothing) the parsers here take over: trunks, NX-OS interface status and
spanning-tree roots.
"""
from __future__ import annotations

import re
import warnings

from ntc_templates.parse import parse_output

from .capture import Device, canonical

TEMPLATE_PLATFORM = {'cisco_xe': 'cisco_ios'}


# ---------------------------------------------------------------------------------------------------------------
# interface names
# ---------------------------------------------------------------------------------------------------------------
_LONG = [
    ('hundredgigabitethernet', 'Hu'), ('hundredgige', 'Hu'), ('fortygigabitethernet', 'Fo'), ('twentyfivegige', 'Twe'),
    ('twentyfivegigabitethernet', 'Twe'), ('tengigabitethernet', 'Te'), ('fivegigabitethernet', 'Fi'),
    ('twogigabitethernet', 'Tw'), ('appgigabitethernet', 'Ap'), ('gigabitethernet', 'Gi'), ('fastethernet', 'Fa'),
    ('ethernet', 'Eth'), ('port-channel', 'Po'), ('vlan', 'Vl'), ('loopback', 'Lo'), ('tunnel', 'Tu'),
    ('management', 'mgmt'), ('mgmt', 'mgmt'), ('serial', 'Se'), ('bluetooth', 'Bl'), ('null', 'Nu'),
]
_SHORT = {'hu': 'Hu', 'fo': 'Fo', 'twe': 'Twe', 'te': 'Te', 'fi': 'Fi', 'tw': 'Tw', 'ap': 'Ap', 'gi': 'Gi',
          'fa': 'Fa', 'eth': 'Eth', 'et': 'Eth', 'po': 'Po', 'vl': 'Vl', 'lo': 'Lo', 'tu': 'Tu', 'mgmt': 'mgmt',
          'se': 'Se', 'bl': 'Bl', 'nu': 'Nu'}


def short_if(name: str) -> str:
    """GigabitEthernet1/0/1 -> Gi1/0/1, Ethernet1/3 -> Eth1/3 (kept as given when not recognised)"""
    if not name:
        return ''
    n = name.strip()
    low = n.lower()
    for long, s in _LONG:
        if low.startswith(long):
            return s + n[len(long):].strip()
    m = re.match(r'([A-Za-z-]+)\s*(\d.*)$', n)
    if m and m.group(1).lower() in _SHORT:
        return _SHORT[m.group(1).lower()] + m.group(2)
    return n


def if_key(name: str) -> str:
    return short_if(name).lower()


def neighbour_name(name: str) -> str:
    """CDP/LLDP names: drop the domain and a serial in brackets - SITE-SW01.example.com(FOC1234) -> SITE-SW01"""
    if not name:
        return ''
    n = re.sub(r'\(.*?\)\s*$', '', name.strip())
    if not re.match(r'^\d+\.\d+\.\d+\.\d+$', n):
        n = n.split('.')[0]
    return n


# ---------------------------------------------------------------------------------------------------------------
# ntc-templates, with the command written the ways the index knows it
# ---------------------------------------------------------------------------------------------------------------
def _variants(text: str, platform: str) -> list[str]:
    c = canonical(text)
    out = [text, c, c.replace('neighbors', 'neighbor')]
    if platform == 'cisco_nxos':
        out.append(c.replace('interfaces', 'interface'))
    seen: list[str] = []
    for x in out:
        if x not in seen:
            seen.append(x)
    return seen


_NTC_CACHE: dict = {}


def ntc(d: Device, *commands: str) -> list[dict]:
    """records for the first of the commands (canonical names) the device has and a template reads (cached per device)"""
    key = (id(d), commands)
    hit = _NTC_CACHE.get(key)
    if hit is not None and hit[0] is d:
        return hit[1]
    rows = _ntc(d, *commands)
    _NTC_CACHE[key] = (d, rows)
    return rows


def clear_cache() -> None:
    _NTC_CACHE.clear()


def _ntc(d: Device, *commands: str) -> list[dict]:
    plat = TEMPLATE_PLATFORM.get(d.platform, d.platform)
    for want in commands:
        for c in d.commands:
            if c.status != 'ok' or canonical(c.text) != want:
                continue
            for v in _variants(c.text, d.platform):
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter('ignore')
                        rows = parse_output(platform=plat, command=v, data=c.output + '\n')
                except Exception:
                    continue
                if rows:
                    return rows
    return []


# ---------------------------------------------------------------------------------------------------------------
# own parsers
# ---------------------------------------------------------------------------------------------------------------
def parse_trunks(text: str) -> list[dict]:
    """show interfaces trunk (IOS / IOS-XE / NX-OS): mode, status, native VLAN, allowed / active / forwarding VLANs"""
    ports: dict[str, dict] = {}
    section, last = None, None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or set(line.strip()) <= set('-'):
            continue
        low = line.lower()
        if low.startswith('port '):
            if 'allowed and active' in low:
                section = 'active'
            elif 'allowed on trunk' in low:
                section = 'allowed'
            elif 'forwarding' in low or 'spanning tree' in low:
                section = 'forwarding'
            elif 'mode' in low or 'native' in low:
                section = 'head'
            else:
                section = 'other'
            continue
        if line[0].isspace():
            if section in ('allowed', 'active', 'forwarding') and last is not None:
                last[section] = (last.get(section, '') + line.strip()).strip()
            continue
        parts = line.split()
        if not re.match(r'^[A-Za-z]', parts[0]) or section in (None, 'other'):
            continue
        rec = ports.setdefault(if_key(parts[0]), {'port': short_if(parts[0])})
        last = rec
        if section == 'head':
            if len(parts) >= 5 and parts[2].lower() in ('802.1q', 'isl', 'n-802.1q', 'n-isl', 'negotiate'):
                rec.update(mode=parts[1], encapsulation=parts[2], status=parts[3], native_vlan=parts[4])
            elif len(parts) >= 3:                       # NX-OS: Port, Native Vlan, Status, Port Channel
                rec.update(native_vlan=parts[1], status=parts[2],
                           port_channel=short_if(parts[3]) if len(parts) > 3 and parts[3] != '--' else '')
        else:
            rec[section] = ' '.join(parts[1:])
    return list(ports.values())


def parse_fixed_table(text: str, header_start: str = 'Port') -> list[dict]:
    """a column table whose header repeats (NX-OS show interface status): columns by header position"""
    rows, cols = [], None
    for line in text.splitlines():
        if not line.strip() or set(line.strip()) <= set('-'):
            continue
        if line.startswith(header_start + ' '):
            names = re.findall(r'\S+', line)
            cols = [(n.lower(), line.index(n)) for n in names]
            continue
        if not cols:
            continue
        rec = {}
        for i, (n, start) in enumerate(cols):
            end = cols[i + 1][1] if i + 1 < len(cols) else len(line)
            rec[n] = line[start:end].strip() if i + 1 < len(cols) else line[start:].strip()
        if rec.get(cols[0][0]):
            rows.append(rec)
    return rows


def parse_vlans(text: str) -> list[dict]:
    """show vlan (IOS / IOS-XE / NX-OS) by column position - VLAN names may hold spaces ("Packing VLAN")"""
    rows, cols, cur = [], None, None
    for line in text.splitlines():
        if re.match(r'^VLAN\s+Name\s+Status\s+Ports', line):
            cols = (line.index('Name'), line.index('Status'), line.index('Ports'))
            continue
        if cols is None:
            continue
        if re.match(r'^VLAN\s+Type', line) or re.match(r'^Remote SPAN|^Primary\s+Secondary', line):
            break
        if not line.strip() or set(line.strip()) <= set('- '):
            continue
        if re.match(r'^\d+\s', line):
            n, st, pt = cols
            cur = {'vlan_id': line[:n].strip(), 'vlan_name': line[n:st].strip(), 'status': line[st:pt].strip().split(' ')[0],
                   'interfaces': [x.strip() for x in line[pt:].split(',') if x.strip()]}
            if not cur['status']:                       # a name longer than its column pushes the rest right
                parts = line[n:].rsplit(None, 1)
                m = re.match(r'^(.*?)\s+(active|act/lshut|act/unsup|suspended|sus/lshut)\s*(.*)$', line[n:])
                if m:
                    cur.update(vlan_name=m.group(1).strip(), status=m.group(2),
                               interfaces=[x.strip() for x in m.group(3).split(',') if x.strip()])
            rows.append(cur)
        elif cur is not None and line.startswith(' '):
            cur['interfaces'] += [x.strip() for x in line.split(',') if x.strip()]
    return rows


def parse_stp_roots(text: str) -> list[dict]:
    """show spanning-tree: the root bridge of each VLAN / instance, and whether this switch is it"""
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r'^(VLAN\d+|MST\d+)\s*$', line.strip())
        if m:
            cur = {'vlan': m.group(1), 'root_priority': '', 'root_address': '', 'root_port': '', 'is_root': False,
                   'bridge_priority': '', 'protocol': ''}
            out.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        m = re.match(r'Spanning tree enabled protocol (\S+)', s)
        if m:
            cur['protocol'] = m.group(1)
        m = re.match(r'Root ID\s+Priority\s+(\d+)', s)
        if m:
            cur['_in'] = 'root'; cur['root_priority'] = m.group(1)
        m = re.match(r'Bridge ID\s+Priority\s+(\d+)', s)
        if m:
            cur['_in'] = 'bridge'; cur['bridge_priority'] = m.group(1)
        m = re.match(r'Address\s+([0-9a-fA-F.]+)', s)
        if m and cur.get('_in') == 'root' and not cur['root_address']:
            cur['root_address'] = m.group(1)
        if 'This bridge is the root' in s:
            cur['is_root'] = True
        m = re.match(r'Port\s+\d+\s+\((\S+)\)', s)
        if m and cur.get('_in') == 'root':
            cur['root_port'] = short_if(m.group(1))
    for r in out:
        r.pop('_in', None)
    return out


def parse_route_summary(text: str) -> dict:
    """counts by source from show ip route summary (IOS) - {'connected': 3, 'static': 1, ...}"""
    out = {}
    for line in text.splitlines():
        m = re.match(r'^(connected|static|application|ospf \d+|eigrp \d+|bgp \d+|rip|isis|local|internal|Total)\s+(\d+)\s+(\d+)', line.strip(), re.I)
        if m and m.group(1).lower() != 'internal':
            out[m.group(1).lower()] = int(m.group(2)) + int(m.group(3))
    m = re.search(r'Total number of routes:\s*(\d+)', text)
    if m:
        out['total'] = int(m.group(1))
    return out


def default_route(text: str) -> str:
    """the next hop(s) of the default route (show ip route 0.0.0.0, IOS / IOS-XE / NX-OS)"""
    if re.search(r'not in table|% Network not', text, re.I):
        return ''
    hops = re.findall(r'^\s*\*\s*(\d+\.\d+\.\d+\.\d+)\s*(?:,|$)', text, re.M)      # IOS:  * 10.20.30.1
    hops += re.findall(r'\*?via\s+(\d+\.\d+\.\d+\.\d+)', text)                      # NX-OS: *via 10.20.30.1, Vlan10
    if not hops and re.search(r'directly connected', text):
        hops = ['directly connected']
    seen = []
    for h in hops:
        if h not in seen:
            seen.append(h)
    return ', '.join(seen[:4])


def config_value(cfg: str, pattern: str) -> str:
    m = re.search(pattern, cfg, re.M)
    return m.group(1).strip() if m else ''


def parse_stack(text: str) -> list[dict]:
    """show version (IOS / IOS-XE): one entry per stack member - number, model, serial, base MAC, version, active.
    The top of the output belongs to the active member; each 'Switch 0N' block to member N."""
    members: dict[int, dict] = {}
    active = 1
    for m in re.finditer(r'^\s*(\*?)\s*(\d{1,2})\s+\d+\s+(\S+)\s+(\S+)\s+\S+', text, re.M):
        star, num, model, ver = m.group(1), int(m.group(2)), m.group(3), m.group(4)
        if re.match(r'^[A-Z0-9][\w-]*\d[\w-]*$', model) and re.match(r'^\d+\.\d+', ver):
            members.setdefault(num, {'num': num})
            members[num].update(model=model, version=ver)
            if star:
                active = num
    blocks = re.split(r'^\s*Switch\s+0?(\d+)\s*$', text, flags=re.M)
    def facts(chunk):
        f = {}
        for key, pat in (('mac', r'Base [Ee]thernet MAC [Aa]ddress\s*:\s*(\S+)'),
                         ('serial', r'System [Ss]erial [Nn]umber\s*:\s*(\S+)'),
                         ('model', r'Model [Nn]umber\s*:\s*(\S+)')):
            mm = re.search(pat, chunk)
            if mm:
                f[key] = mm.group(1)
        return f
    top = facts(blocks[0])
    if top:
        members.setdefault(active, {'num': active}).update(top)
    for i in range(1, len(blocks) - 1, 2):
        num = int(blocks[i])
        members.setdefault(num, {'num': num}).update(facts(blocks[i + 1]))
    out = []
    for num in sorted(members):
        m = members[num]
        m['active'] = num == active
        if m.get('serial') or m.get('model'):
            out.append(m)
    return out
