"""Capture check, run before the full site book: is every network device the captured switches can see captured too?

Fast (CDP / LLDP detail only). Reports:
  missing      network neighbours (switches, routers, WLCs, firewalls) seen in CDP/LLDP with no capture file
  no_config    captured devices with show commands but no running config
  failed       commands the collector failed on
  short        key commands not in a device's capture
Phones, APs, cameras and other end devices are not counted as missing.
"""
from __future__ import annotations

import re

from . import parsers as P
from .capture import canonical

KEY_COMMANDS = ['show version', 'show inventory', 'show cdp neighbors detail', 'show interfaces status', 'show interfaces trunk',
                'show vlan', 'show mac address-table', 'show ip arp']
_AP = re.compile(r'^(cisco\s+)?(AIR-|C91\d\d|CW91\d\d|C9\d{3}AX|MR\d)', re.I)
_NET_PLATFORM = re.compile(r'^(cisco\s+)?(WS-|C9[2-8]|C3\d|C2\d|C1\d|N\dK|N\d|IE-|1783-|ISR|ASR|MS\d|MX\d|CW9800|AIR-CT|FortiGate|FGT|PA-|VEP)', re.I)


DEFAULT_IGNORE = r'WAP|HOST\d|SRV|ESX'
_HOSTISH = re.compile(r'VMware|ESXi?\b|Linux|Windows|Microsoft|Ubuntu|Red ?Hat|server|NetApp|Hyper-V|Synology|Dell|HPE? ProLiant', re.I)
_APISH = re.compile(r'AP Software|Access Point|Cisco AP|AIR-AP|Aironet|Meraki MR|Catalyst 91\d\d|C91\d\d|CW91\d\d|WAP\d', re.I)


def ignored(name: str, platform: str, caps: str, desc: str = '', pattern: str = DEFAULT_IGNORE) -> str:
    """why a neighbour is not expected to have a capture ('' when it is): access points, hosts / servers, phones, your name pattern"""
    caps = caps or ''
    netcaps = re.search(r'Switch|Router', caps) or re.search(r'(^|[ ,])(B|R)($|[ ,])', caps)
    if _AP.match(platform or '') or _APISH.search(platform or '') or _APISH.search(desc or '') or re.search(r'\bWAP\d', name or '', re.I):
        return 'access point'
    if 'Trans-Bridge' in caps and not re.search(r'Switch', caps):
        return 'access point'
    if re.search(r'\bHost\b', caps) and not netcaps:
        return 'host'
    if _HOSTISH.search(platform or '') or _HOSTISH.search(desc or ''):
        return 'host'
    if re.search(r'phone', caps, re.I) and not netcaps:
        return 'phone'
    if pattern:
        try:
            if re.search(pattern, name or '', re.I):
                return 'name matches the ignore list'
        except re.error:
            pass
    return ''


def _network_device(platform: str, caps: str) -> bool:
    if _AP.match(platform or ''):
        return False
    if re.search(r'Switch|Router', caps or '') or re.search(r'(^|[ ,])(B|R)($|[ ,])', caps or ''):
        return True
    return bool(_NET_PLATFORM.match(platform or ''))


def precheck(devices, ignore_pattern: str = DEFAULT_IGNORE) -> dict:
    names = {d.hostname.lower() for d in devices}
    missing: dict[str, dict] = {}
    skipped = {}
    for d in devices:
        rows = [('CDP', r.get('neighbor_name') or r.get('chassis_id', ''), r.get('mgmt_address') or r.get('interface_ip') or '',
                 r.get('platform', ''), r.get('capabilities', ''), r.get('local_interface', ''))
                for r in P.ntc(d, 'show cdp neighbors detail')]
        rows += [('LLDP', r.get('neighbor_name', ''), r.get('mgmt_address', ''), (r.get('neighbor_description') or '')[:60],
                  r.get('capabilities', ''), r.get('local_interface', ''))
                 for r in P.ntc(d, 'show lldp neighbors detail')]
        for proto, raw, ip, plat, caps, lp in rows:
            name = P.neighbour_name(raw)
            if not name or name.lower() in names:
                continue
            why = ignored(name, plat if proto == 'CDP' else '', caps, plat if proto == 'LLDP' else '', ignore_pattern)
            if why:
                skipped[name] = why
                continue
            plat_short = re.sub(r'^cisco\s+', '', plat or '', flags=re.I)
            if not _network_device(plat_short if proto == 'CDP' else '', caps) and not (proto == 'LLDP' and re.search(r'Cisco IOS|NX-OS|Cisco', plat or '')):
                continue
            # factory-default names ('Switch') are many different devices: tell them apart by IP
            key = (name.lower(), ip) if name.lower() in ('switch', 'router', 'stratix') else (name.lower(), '')
            e = missing.setdefault(key, {'name': name, 'ip': '', 'platform': '', 'via': set(), 'seen_on': []})
            e['ip'] = e['ip'] or ip
            if proto == 'CDP' and plat_short:
                e['platform'] = plat_short
            elif not e['platform']:
                e['platform'] = plat_short
            e['via'].add(proto)
            where = ('%s %s' % (d.hostname, P.short_if(lp))).strip()
            if lp and where not in e['seen_on']:
                e['seen_on'].append(where)
    no_config = sorted(d.hostname for d in devices if not d.config)
    failed = {d.hostname: [c.text for c in d.commands if c.status == 'failed'] for d in devices}
    failed = {h: c for h, c in failed.items() if c}
    short = {}
    from .wlc import is_wlc
    for d in devices:
        have = {canonical(c.text) for c in d.commands if c.status in ('ok', 'invalid', 'disabled', 'empty')}
        if is_wlc(d):
            want = {'show ap config general': 'show ap config general (AP inventory)',
                    'show ap cdp neighbors': 'show ap cdp neighbors (AP switch ports)',
                    'show redundancy': 'show redundancy / show chassis (HA state)',
                    'show cdp neighbors detail': 'show cdp neighbors detail'}
            lack = [txt for k, txt in want.items()
                    if not any(h == k or h.startswith(k) for h in have)
                    and not (k == 'show redundancy' and any(h.startswith('show chassis') for h in have))
                    and not (k == 'show ap config general' and 'show ap summary' in have)]
            if lack:
                short[d.hostname] = lack
            continue
        lack = [k for k in KEY_COMMANDS if k not in have and not (k == 'show interfaces trunk' and 'show interface trunk' in have)]
        if d.platform == 'cisco_nxos':
            lack = [k for k in lack if k not in ('show ip arp',)]
        if lack and len(lack) < len(KEY_COMMANDS):
            short[d.hostname] = lack
        elif lack:
            short[d.hostname] = ['no show commands at all']
    out_missing = []
    for e in sorted(missing.values(), key=lambda e: (e['name'].upper(), e['ip'])):
        out_missing.append({'name': e['name'], 'ip': e['ip'], 'platform': e['platform'], 'via': ' + '.join(sorted(e['via'])),
                            'seen_on': e['seen_on'][:6], 'seen_count': len(e['seen_on'])})
    kinds = {}
    for n, why in skipped.items():
        kinds[why] = kinds.get(why, 0) + 1
    return {'devices': len(devices), 'missing': out_missing, 'no_config': no_config, 'failed': failed, 'short': short,
            'ignored': kinds,
            'problems': len(out_missing) + len(no_config) + len(failed) + len(short)}


def merge_devices(lists):
    """devices from several folders, one per hostname (the newest capture wins)"""
    by = {}
    for devs in lists:
        for d in devs:
            old = by.get(d.hostname.lower())
            if old is None or (d.captured or '') >= (old.captured or ''):
                by[d.hostname.lower()] = d
    return list(by.values())
