"""DNS sheet: reverse DNS, a forward check, and 2 pings for every IP address seen on the site.

Runs from this computer at build time, so it needs to be on the site network (or VPN). Lookups and pings run in
parallel (default 64 at a time). Each IP is validated before it is passed to the system ping command.
"""
from __future__ import annotations

import ipaddress
import platform
import re
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

HEADERS = ['IP Address', 'DNS Name (PTR)', 'Forward Lookup', 'Forward Match', 'Ping 1 (ms)', 'Ping 2 (ms)', 'Result',
           'Switch', 'Switch Port', 'Port Mode', 'VLAN(s)', 'MAC Address', 'OUI', 'Seen As', 'Seen On (ARP / SVI)', 'Checked']
COL_RESULT, COL_MATCH = 7, 4          # 1-based, for colouring

_SEQ = re.compile(r'icmp_seq[=:](\d+).*?time[=<]\s*([\d.]+)\s*ms', re.I)


def collect_ips(sheets: dict) -> list[dict]:
    """Every usable IPv4 address in the book, once, with where it was seen."""
    found: dict[str, dict] = {}

    def add(ip, seen, host='', where='', mac='', oui=''):
        ip = str(ip or '').strip().split('/')[0]
        try:
            a = ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if a.is_multicast or a.is_unspecified or a.is_loopback or a.is_link_local or str(a).endswith('.255'):
            return
        e = found.setdefault(ip, {'ip': ip, 'seen': [], 'host': host, 'where': where, 'mac': mac, 'oui': oui,
                                  'switch': '', 'port': '', 'mode': '', 'vlans': ''})
        if seen not in e['seen']:
            e['seen'].append(seen)
        for k, v in (('host', host), ('where', where), ('mac', mac), ('oui', oui)):
            if v and not e[k]:
                e[k] = v

    def rows(name):
        sh = sheets.get(name)
        if not sh or not sh.header_row:
            return []
        hdr = sh.headers
        return [dict(zip(hdr, r)) for r in sh.rows]

    # ---- where things plug in: MAC -> edge port, port -> mode and VLANs
    ports = {(r.get('Hostname'), r.get('Int')): r for r in rows('Interface Info')}
    trunks = {(r.get('Hostname'), r.get('Interface')): r for r in rows('Trunk Info')}
    switches = {re.sub(r'-\d+$', '', str(r.get('Host') or '')) for r in rows('Devices and Serials')}
    uplink = set()
    for r in rows('CDP Info'):
        uplink.add((r.get('Host'), r.get('Local Interface')))
    for r in rows('LLDP Info'):
        if r.get('System Name') in switches:
            uplink.add((r.get('Filename'), r.get('Local Intf')))
    mac_at: dict[str, list] = {}
    for r in rows('MAC Table'):
        m = re.sub(r'[^0-9a-f]', '', str(r.get('MAC Address') or '').lower())
        if len(m) == 12:
            mac_at.setdefault(m, []).append((r.get('Host'), r.get('Interface'), r.get('VLAN')))

    def mode_vlans(sw, port, seen_vlan=''):
        p = ports.get((sw, port)) or {}
        v = str(p.get('VLAN') or '')
        t = trunks.get((sw, port))
        if t or v == 'trunk' or str(port).startswith('Po'):
            allowed = (t or {}).get('Allowed VLAN') or ''
            txt = 'allowed %s' % allowed if allowed else ''
            if seen_vlan not in (None, ''):
                txt = (txt + '; ' if txt else '') + 'seen in %s' % seen_vlan
            return 'trunk', txt
        if v == 'routed':
            return 'routed', ''
        if v:
            return 'access', v
        return '', str(seen_vlan or '')

    def locate(mac):
        """(switch, port, mode, vlans): the edge port - where no switch sits behind the MAC"""
        m = re.sub(r'[^0-9a-f]', '', str(mac or '').lower())
        hits = [h for h in mac_at.get(m, []) if h[1] and h[1] != 'CPU']
        if not hits:
            return '', '', '', ''
        def rank(h):
            sw, port, vl = h
            mode = mode_vlans(sw, port)[0]
            return (( sw, port) in uplink, mode == 'trunk' or str(port).startswith('Po'), mode != 'access')
        sw, port, vl = sorted(hits, key=rank)[0]
        mode, vlans = mode_vlans(sw, port, vl)
        if (sw, port) in uplink and mode == 'trunk':
            port = port + ' (uplink - end port not captured)'
        return sw, port, mode, vlans

    def add_loc(ip, sw, port, mode, vlans):
        e = found.get(ip)
        if e and not e.get('switch') and sw:
            e.update(switch=sw, port=port, mode=mode, vlans=vlans)

    for r in rows('Devices and Serials'):
        add(r.get('IP'), 'Switch mgmt', r.get('Host'))
    for r in rows('IP Info'):
        if r.get('IP Address'):
            add(r.get('IP Address'), 'Switch SVI', r.get('Host'), 'VLAN %s' % r.get('L2 VLAN'))
    for r in rows('CDP Host'):
        add(r.get('IP'), 'CDP neighbour', r.get('Host'), r.get('Platform') or '')
    for r in rows('AP Info'):
        add(r.get('IP Address'), 'Access point', r.get('WLC') or '', r.get('Cisco AP Name') or '', r.get('MAC Address') or '')
        if r.get('Switch'):
            add_loc(str(r.get('IP Address') or ''), r.get('Switch'), r.get('Switch Int'), *mode_vlans(r.get('Switch'), r.get('Switch Int')))
    for r in rows('ARP Table'):
        add(r.get('IP Address'), 'ARP', r.get('Host'), r.get('Interface') or '', r.get('MAC Address') or '', r.get('OUI') or '')

    # a switch's own addresses: the switch itself; CDP neighbours: the local port; everything else: follow the MAC
    mgmt = {str(r.get('IP') or ''): re.sub(r'-\d+$', '', str(r.get('Host') or '')) for r in rows('Devices and Serials')}
    for r in rows('IP Info'):
        ip = str(r.get('IP Address') or '')
        if ip:
            v = r.get('L2 VLAN')
            label = ('self (management IP, SVI Vlan%s)' if mgmt.get(ip) == r.get('Host') else 'self (SVI Vlan%s)') % v
            add_loc(ip, r.get('Host'), label if str(v).isdigit() else label.replace('Vlan', ''), 'routed', str(v or ''))
    for ip, host in mgmt.items():
        add_loc(ip, host, 'self (management IP)', '', '')
    for r in rows('CDP Info'):
        ip = str(r.get('Remote IP') or '')
        if ip and ip in found and not found[ip].get('switch'):
            mode, vlans = mode_vlans(r.get('Host'), r.get('Local Interface'))
            add_loc(ip, r.get('Host'), r.get('Local Interface'), mode, vlans)
    for e in found.values():
        if not e['switch'] and e['mac']:
            e['switch'], e['port'], e['mode'], e['vlans'] = locate(e['mac'])
    return sorted(found.values(), key=lambda e: tuple(int(x) for x in e['ip'].split('.')))


def _ping(ip: str, count: int, timeout_ms: int) -> list:
    """[ms or None] per ping, using the system ping (no root needed)"""
    ipaddress.IPv4Address(ip)                                  # never pass anything but an address to ping
    mac = platform.system() == 'Darwin'
    wait = ['-W', str(timeout_ms)] if mac else ['-W', str(max(1, round(timeout_ms / 1000)))]
    cmd = ['ping', '-n', '-c', str(count)] + wait + [ip]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=count * (timeout_ms / 1000) + 3).stdout
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return [None] * count
    seqs = {}
    for m in _SEQ.finditer(out):
        seqs[int(m.group(1))] = float(m.group(2))
    base = 0 if 0 in seqs or mac else 1                        # macOS counts from 0, Linux from 1
    return [seqs.get(base + i) for i in range(count)]


def _dns(ip: str):
    try:
        name = socket.gethostbyaddr(ip)[0]
    except (socket.herror, socket.gaierror, OSError):
        return '', '', ''
    try:
        fwd = sorted({a[4][0] for a in socket.getaddrinfo(name, None, socket.AF_INET)})
    except (socket.gaierror, OSError):
        fwd = []
    return name, ', '.join(fwd), ('Yes' if ip in fwd else ('No' if fwd else 'No A record'))


def ping_available() -> bool:
    try:
        subprocess.run(['ping', '-c', '1', '-W', '1', '127.0.0.1'], capture_output=True, timeout=5)
        return True
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False


def run_checks(ips: list[dict], pings: int = 2, workers: int = 64, timeout_ms: int = 1000, progress=None) -> list[list]:
    """progress(step text, fraction 0-1) as each IP finishes"""
    total = len(ips)
    out = {}

    def one(e):
        ip = e['ip']
        name, fwd, match = _dns(ip)
        times = _ping(ip, pings, timeout_ms)
        got = [t for t in times if t is not None]
        result = 'Reachable' if len(got) == pings else ('Partial (%d of %d)' % (len(got), pings) if got else 'No reply')
        cells = [round(t, 1) if t is not None else 'timeout' for t in times]
        return ip, [ip, name, fwd, match if name else '', *cells, result,
                    e['switch'], e['port'], e['mode'], e['vlans'], e['mac'], e['oui'], ', '.join(e['seen']),
                    ('%s %s' % (e['host'], e['where'])).strip(), time.strftime('%Y-%m-%d %H:%M:%S')]

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(one, e): e['ip'] for e in ips}
        for f in as_completed(futs):
            ip = futs[f]
            try:
                k, row = f.result()
                out[k] = row
            except Exception as exc:                              # one bad address never stops the sheet
                out[ip] = [ip, '', '', '', '', '', 'Error: %s' % exc] + [''] * 9
            done += 1
            if progress:
                progress('DNS + ping: %s of %s IPs (now %s)' % (format(done, ','), format(total, ','), ip), done / max(total, 1))
    return [out[e['ip']] for e in ips if e['ip'] in out]
