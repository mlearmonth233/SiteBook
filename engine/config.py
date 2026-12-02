"""Read the few facts the site book needs from a running config - and nothing else.

Only these are taken: interface descriptions, IP addresses (primary and secondary), DHCP helpers, VRF,
channel-group number and mode, voice VLAN, shutdown; ip routing; static routes and their names;
snmp-server location; REP, DLR, PTP and NTP being configured; StackWise Virtual / VSS links.
Passwords, secrets, keys, communities, users, certificates and AAA lines are never read or kept.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field

from .parsers import short_if


@dataclass
class Intf:
    name: str
    description: str = ''
    ips: list = field(default_factory=list)          # [(ip, mask, secondary: bool)]
    helper: bool = False
    vrf: str = ''
    channel_group: str = ''
    channel_mode: str = ''
    voice_vlan: str = ''
    shutdown: bool = False
    svl: bool = False                                 # stackwise-virtual link / dual-active
    svl_link: str = ''
    dad: bool = False


@dataclass
class Config:
    interfaces: dict = field(default_factory=dict)    # short name -> Intf
    ip_routing: bool | None = None
    static_routes: list = field(default_factory=list)  # [(dest, mask, next hop, name)]
    snmp_location: str = ''
    rep: bool = False
    dlr: bool = False
    ptp_mode: str = ''
    ntp: bool = False
    vss: bool = False


def _mask(prefix: str) -> str:
    try:
        return str(ipaddress.IPv4Network('0.0.0.0/%s' % prefix).netmask)
    except ValueError:
        return ''


_ADDR = re.compile(r'^\s+ip address (\d+\.\d+\.\d+\.\d+)(?:/(\d+)| (\d+\.\d+\.\d+\.\d+))?(\s+secondary)?')
_ROUTE = re.compile(r'^ip route (?:vrf \S+ )?(\d+\.\d+\.\d+\.\d+)(?:/(\d+)| (\d+\.\d+\.\d+\.\d+))\s+(\S+)(?:.*?\bname (\S+))?')


def parse_config(text: str, platform: str = '') -> Config:
    cfg = Config()
    if not text:
        return cfg
    cur: Intf | None = None
    nxos = platform == 'cisco_nxos'
    routing_default = nxos       # NX-OS routes by default; IOS needs 'ip routing' (L3 switches show it)
    seen_no_routing = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.startswith('!'):
            if line.startswith('!'):
                cur = None
            continue
        if not line.startswith(' '):
            cur = None
            low = line.lower()
            if low.startswith('interface '):
                name = short_if(line.split(None, 1)[1].strip())
                cur = cfg.interfaces.setdefault(name, Intf(name))
            elif low.startswith('ip routing'):
                cfg.ip_routing = True
            elif low.startswith('no ip routing'):
                seen_no_routing = True
            elif low.startswith('ip route '):
                m = _ROUTE.match(line)
                if m:
                    mask = _mask(m.group(2)) if m.group(2) else m.group(3)
                    cfg.static_routes.append((m.group(1), mask, m.group(4), m.group(5) or ''))
            elif low.startswith('snmp-server location '):
                cfg.snmp_location = line.split(None, 2)[2].strip()
            elif low.startswith('rep ') or low.startswith('rep admin'):
                cfg.rep = True
            elif low.startswith('ptp mode'):
                cfg.ptp_mode = line.split(None, 2)[2].strip() if len(line.split()) > 2 else 'configured'
            elif low.startswith('ptp profile') or low.startswith('feature ptp'):
                cfg.ptp_mode = cfg.ptp_mode or 'configured'
            elif low.startswith('ntp server') or low.startswith('ntp peer'):
                cfg.ntp = True
            elif low.startswith('dlr ') or low.startswith('dlr'):
                cfg.dlr = True
            elif low.startswith('switch virtual domain'):
                cfg.vss = True
            continue
        if cur is None:
            continue
        s = line.strip()
        low = s.lower()
        if low.startswith('description '):
            cur.description = s.split(None, 1)[1]
        elif low.startswith('ip address '):
            m = _ADDR.match(line)
            if m:
                mask = _mask(m.group(2)) if m.group(2) else (m.group(3) or '')
                cur.ips.append((m.group(1), mask, bool(m.group(4))))
        elif low.startswith('ip helper-address') or low.startswith('ip dhcp relay address'):
            cur.helper = True
        elif low.startswith('vrf forwarding') or low.startswith('ip vrf forwarding') or low.startswith('vrf member'):
            cur.vrf = s.split()[-1]
        elif low.startswith('channel-group '):
            parts = s.split()
            cur.channel_group = parts[1] if len(parts) > 1 else ''
            if 'mode' in parts:
                i = parts.index('mode')
                cur.channel_mode = parts[i + 1] if i + 1 < len(parts) else ''
        elif low.startswith('switchport voice vlan'):
            cur.voice_vlan = s.split()[-1]
        elif low == 'shutdown':
            cur.shutdown = True
        elif low.startswith('stackwise-virtual link') or low.startswith('switch virtual link'):
            cur.svl = True
            cur.svl_link = s.split()[-1]
        elif low.startswith('stackwise-virtual dual-active-detection') or low.startswith('dual-active'):
            cur.dad = True
        elif low.startswith('rep segment'):
            cfg.rep = True
        elif low.startswith('ptp '):
            cfg.ptp_mode = cfg.ptp_mode or 'configured'
    if cfg.ip_routing is None:
        cfg.ip_routing = routing_default and not seen_no_routing
    return cfg


def network_of(ip: str, mask: str) -> str:
    try:
        return str(ipaddress.IPv4Network('%s/%s' % (ip, mask), strict=False).network_address)
    except ValueError:
        return ''


_RFC1918 = [ipaddress.IPv4Network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')]


def is_private(ip: str) -> bool:
    """RFC1918 only"""
    try:
        a = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return any(a in n for n in _RFC1918)
