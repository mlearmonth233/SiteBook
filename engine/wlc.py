"""Wireless controllers: Catalyst 9800 (IOS-XE) and AireOS. AP inventory, AP uplinks, clients per AP, HA state.

Reads whichever of these a capture has (abbreviations and '| include' filters are fine):
  show ap config general      name, MAC, IP / DHCP, location, tags, controllers, model, version, serial
  show ap summary             name, model, MAC, IP, state, location (fills gaps)
  show ap ethernet statistics AP uplink status / speed / duplex
  show ap cdp neighbors       AP -> switch and port (AireOS: show ap cdp neighbors all)
  show wireless client summary / show client summary   clients per AP
  show redundancy, show chassis (9800); show redundancy summary (AireOS)
"""
from __future__ import annotations

import collections
import re

from .capture import canonical
from .parsers import neighbour_name, short_if

_KV = re.compile(r'^\s*([A-Za-z][\w /()\-.]*?)\s*(?:\.{2,}|:)\s*(.*?)\s*$')


def is_wlc(d) -> bool:
    if d.platform == 'cisco_wlc':
        return True
    v = d.output('show version') + d.output('show inventory')
    return bool(re.search(r'C9800|CW9800|9800-(?:40|80|L|CL)|Cisco Controller|AIR-CT\d', v))


def _out(d, *names):
    """output of the first command (canonical name, or its prefix) that the device has"""
    for want in names:
        for c in d.commands:
            if c.status == 'ok' and (canonical(c.text) == want or canonical(c.text).startswith(want + ' ')):
                return c.output
    return ''


def parse_ap_config_general(text: str) -> list[dict]:
    """one dict per AP; keys are the labels lower-cased ('cisco ap name', 'mac address', ...)"""
    aps, cur = [], None
    for line in text.splitlines():
        m = _KV.match(line)
        if not m:
            continue
        key, val = m.group(1).strip().lower(), m.group(2).strip()
        if key == 'cisco ap name':
            cur = {'cisco ap name': val}
            aps.append(cur)
        elif cur is not None and key not in cur:
            cur[key] = val
    return aps


def _table(text: str, first: str) -> list[dict]:
    """a fixed-column table whose header starts with `first` and is followed by a dashed line"""
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if l.strip().startswith(first) and i + 1 < len(lines) and set(lines[i + 1].strip()) <= set('-') and lines[i + 1].strip():
            head = l
            cols = [(m.start(), m.group(0).strip()) for m in re.finditer(r'\S+(?: \S+)*', head)]
            rows = []
            for row in lines[i + 2:]:
                if not row.strip() or re.match(r'^\S+[#>]', row):
                    break
                cells = {}
                for k, (start, name) in enumerate(cols):
                    end = cols[k + 1][0] if k + 1 < len(cols) else None
                    cells[name.lower()] = row[start:end].strip() if end else row[start:].strip()
                rows.append(cells)
            return rows
    return []


def parse_ap_summary(text: str) -> dict:
    out = {}
    for r in _table(text, 'AP Name'):
        name = r.get('ap name', '').split()[0] if r.get('ap name') else ''
        if not name:
            continue
        ip = next((v for k, v in r.items() if k.startswith('ip address')), '')
        out[name] = {'model': r.get('ap model', ''), 'mac': r.get('ethernet mac', '') or r.get('mac address', ''),
                     'ip': ip.split()[0] if ip else '', 'state': r.get('state', ''), 'location': r.get('location', '')}
    if not out:                                  # AireOS: AP Name  Slots  AP Model  Ethernet MAC  Location  Country  IP Address  Clients
        for m in re.finditer(r'^(\S+)\s+\d+\s+(\S+)\s+([0-9a-f:.]{12,17})\s+(.*?)\s+[A-Z]{2}\s+(\d+\.\d+\.\d+\.\d+)', text, re.M):
            out[m.group(1)] = {'model': m.group(2), 'mac': m.group(3), 'location': m.group(4).strip(), 'ip': m.group(5), 'state': ''}
    return out


def parse_ap_ethernet(text: str) -> dict:
    """AP -> (status, speed, duplex) of its first wired interface"""
    out, ap = {}, None
    for line in text.splitlines():
        m = re.match(r'^\s*AP Name\s*:\s*(\S+)', line)
        if m:
            ap = m.group(1)
            continue
        m = re.match(r'^\s*(GigabitEthernet\d+|TenGigabitEthernet\d+|MultiGigabitEthernet\d+|Ethernet\d+|LAN\d+)\s+(UP|DOWN)\s+(\S+(?:\s+Mbps)?)\s+(\S+)', line, re.I)
        if m and ap and ap not in out:
            speed = re.sub(r'\s*Mbps', '', m.group(3))
            out[ap] = (m.group(2).upper(), speed, m.group(4))
    return out


def parse_ap_cdp(text: str) -> dict:
    """AP -> (switch, port, switch IP) from 'show ap cdp neighbors' (9800 and AireOS)"""
    out = {}
    for m in re.finditer(r'^(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)', text, re.M):
        out.setdefault(m.group(1), (neighbour_name(m.group(3)), short_if(m.group(5)), m.group(4)))
    return out


def parse_clients(text: str) -> collections.Counter:
    c = collections.Counter()
    for m in re.finditer(r'^[0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4}\s+(\S+)', text, re.M | re.I):
        c[m.group(1)] += 1
    for m in re.finditer(r'^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\s+(\S+)', text, re.M | re.I):     # AireOS client summary
        c[m.group(1)] += 1
    return c


def parse_ha(d) -> list[list]:
    """WLC HA STATE rows: State, Controller, Unit, Local State, Peer State, Mode / Port, Detail"""
    red = _out(d, 'show redundancy summary', 'show redundancy')
    chassis = _out(d, 'show chassis')
    if not red and not chassis:
        return [['NO DATA', d.hostname, '', '', '', '', "No redundancy output in the capture - add 'show redundancy summary'."]]
    def grab(pat, text=red):
        m = re.search(pat, text, re.I | re.M)
        return m.group(1).strip() if m else ''
    mode = grab(r'(?:Operating Redundancy Mode|Redundancy Mode)\s*=\s*(.+)$')
    local = grab(r'(?:Local State|Current Software state)\s*=\s*(.+)$')
    peer = grab(r'Peer State\s*=\s*(.+)$') or grab(r'Peer Processor Information.*?Current Software state\s*=\s*(.+?)$', red.replace('\n', ' \n'))
    unit = grab(r'Unit\s*=\s*(\S+)')
    if chassis:
        act = re.search(r'^\s*\*\s*(\d+)\s+Active', chassis, re.M)
        unit = unit or ('chassis %s active' % act.group(1) if act else '')
        sb = re.search(r'^\s*(\d+)\s+Standby\s+\S+\s+\d+\s+\S+\s+(\S+)', chassis, re.M)
        if sb and not peer:
            peer = 'STANDBY %s' % sb.group(2).upper()
    ok = 'ACTIVE' in local.upper() and 'STANDBY HOT' in peer.upper() if local and peer else False
    state = 'OK' if ok else ('CHECK' if (local or peer) else 'NO DATA')
    detail = 'Active with a hot standby.' if ok else ('Peer is not STANDBY HOT - check the pair.' if peer else 'No peer state in the output.')
    return [[state, d.hostname, unit, local, peer, mode, detail]]


_CACHE: dict = {}


def ap_inventory(d) -> list[dict]:
    """every AP the controller knows, merged from the commands it has (worked out once per device)"""
    hit = _CACHE.get(id(d))
    if hit and hit[0] is d:
        return hit[1]
    aps = _ap_inventory(d)
    _CACHE[id(d)] = (d, aps)
    return aps


def _ap_inventory(d) -> list[dict]:
    general = parse_ap_config_general(_out(d, 'show ap config general'))
    summary = parse_ap_summary(_out(d, 'show ap summary'))
    eth = parse_ap_ethernet(_out(d, 'show ap ethernet statistics'))
    cdp = parse_ap_cdp(_out(d, 'show ap cdp neighbors', 'show ap cdp neighbors all'))
    clients = parse_clients(_out(d, 'show wireless client summary', 'show client summary'))
    aps = collections.OrderedDict()
    for g in general:
        name = g.get('cisco ap name', '')
        if not name:
            continue
        ipconf = g.get('ip address configuration', '')
        aps[name] = {
            'name': name, 'mac': g.get('mac address', ''), 'ip': g.get('ip address', ''),
            'location': '' if g.get('cisco ap location', '').lower() == 'default location' else g.get('cisco ap location', ''),
            'version': g.get('ios version', '') or g.get('sw version', '') or g.get('software version', ''),
            'image': g.get('ap image', ''), 'model': g.get('ap model', ''), 'serial': g.get('ap serial number', ''),
            'ip_config': 'DHCP' if 'dhcp' in ipconf.lower() else (('Static assigned (%s)' % g.get('ip address', '')) if ipconf else ''),
            'static_ip': g.get('static ip address', '') if 'static' in ipconf.lower() else '',
            'group': g.get('policy tag name', '') or g.get('ap group name', ''),
            'site_tag': g.get('site tag name', ''), 'rf_tag': g.get('rf tag name', ''),
            'primary': g.get('primary cisco controller name', '') or g.get('primary cisco controller ip address', '') or g.get('primary cisco switch name', ''),
            'secondary': g.get('secondary cisco controller name', '') or g.get('secondary cisco controller ip address', ''),
            'tertiary': g.get('tertiary cisco controller name', '') or g.get('tertiary cisco controller ip address', ''),
        }
    for name, s in summary.items():
        e = aps.setdefault(name, {'name': name})
        for k in ('model', 'mac', 'ip', 'location', 'state'):
            if s.get(k) and not e.get(k):
                e[k] = s[k] if not (k == 'location' and s[k].lower() == 'default location') else ''
    for name, e in aps.items():
        st = eth.get(name)
        e['ap_status'], e['ap_speed'], e['ap_duplex'] = st if st else ('', '', '')
        sw = cdp.get(name)
        e['cdp_switch'], e['cdp_port'], e['cdp_switch_ip'] = sw if sw else ('', '', '')
        e['clients'] = clients.get(name, 0)
        e['wlc'] = d.hostname
    return list(aps.values())
