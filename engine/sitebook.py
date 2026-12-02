"""Build the site book: parsed captures -> tables -> a formatted Excel workbook.

    model = build(devices)              # dict of sheet name -> Table
    write_xlsx(model, path, site=...)

Nothing from the running configs goes into the book except non-secret facts read from them
(SNMP location, domain name, default gateway). Passwords, keys and communities are never copied.
"""
from __future__ import annotations

import collections
import datetime as dt
import re
from dataclasses import dataclass, field

from .capture import Device, canonical
from . import parsers as P

PLATFORM_LABEL = {'cisco_xe': 'IOS-XE', 'cisco_ios': 'IOS', 'cisco_nxos': 'NX-OS', 'cisco_asa': 'ASA', 'cisco_wlc': 'AireOS'}


@dataclass
class Table:
    title: str
    columns: list
    rows: list = field(default_factory=list)
    note: str = ''
    widths: dict = field(default_factory=dict)


def _j(v) -> str:
    if v is None:
        return ''
    if isinstance(v, (list, tuple)):
        return ', '.join(str(x) for x in v if str(x).strip())
    return str(v).strip()


def _int(v):
    s = _j(v)
    return int(s) if re.fullmatch(r'\d+', s) else s


def _mac(m: str) -> str:
    h = re.sub(r'[^0-9a-fA-F]', '', m or '').lower()
    return '%s.%s.%s' % (h[0:4], h[4:8], h[8:12]) if len(h) == 12 else (m or '')


# =============================================================================================================
def build(devices: list[Device], progress=None) -> dict[str, Table]:
    # the step numbers below are milestones; this maps them to share of the run time (measured on 112 devices)
    knots = [(0, 0), (10, 0), (25, 5), (40, 13), (60, 56), (72, 99), (100, 100)]

    def step(name, pct):
        if not progress:
            return
        for (a, ta), (b, tb) in zip(knots, knots[1:]):
            if pct <= b:
                progress(name, ta + (tb - ta) * (pct - a) / ((b - a) or 1))
                return
        progress(name, 100)

    names = {d.hostname.lower(): d for d in devices}
    T: dict[str, Table] = {}

    # ---------------------------------------------------------------------------------------------- per device
    step('Reading device facts', 10)
    facts = {}
    for d in devices:
        ver = (P.ntc(d, 'show version') or [{}])[0]
        inv = P.ntc(d, 'show inventory')
        f = {'platform': PLATFORM_LABEL.get(d.platform, d.platform)}
        if d.platform == 'cisco_nxos':
            chassis = next((r for r in inv if 'chassis' in (r.get('name', '') + r.get('descr', '')).lower()), inv[0] if inv else {})
            f['model'] = chassis.get('pid') or _j(ver.get('platform'))
            f['serial'] = chassis.get('sn') or _j(ver.get('serial'))
            f['version'] = _j(ver.get('os'))
            f['image'] = _j(ver.get('boot_image'))
            f['reload'] = _j(ver.get('last_reboot_reason'))
            f['members'] = 1
        else:
            hw = ver.get('hardware') or []
            f['model'] = _j(hw[0] if hw else (inv[0].get('pid') if inv else ''))
            f['serial'] = _j(ver.get('serial'))
            f['version'] = _j(ver.get('version'))
            f['image'] = _j(ver.get('running_image') or ver.get('software_image'))
            f['reload'] = _j(ver.get('reload_reason'))
            f['members'] = max(1, len(hw))
        f['uptime'] = _j(ver.get('uptime'))
        cfg = d.config
        f['location'] = P.config_value(cfg, r'^snmp-server location\s+(.+)$')
        f['domain'] = P.config_value(cfg, r'^ip domain[ -]name\s+(\S+)')
        f['gateway'] = P.config_value(cfg, r'^ip default-gateway\s+(\S+)') or P.default_route(d.output('show ip route 0.0.0.0'))
        f['inventory'] = inv
        facts[d.hostname] = f

    # ---------------------------------------------------------------------------------------------- neighbours
    step('Neighbours and links', 25)
    nbrs = []                      # one row per (device, local port, neighbour)
    for d in devices:
        seen = {}
        for r in P.ntc(d, 'show cdp neighbors detail'):
            name = P.neighbour_name(r.get('neighbor_name') or r.get('chassis_id', ''))
            key = (P.if_key(r.get('local_interface', '')), name.lower())
            seen[key] = {'device': d.hostname, 'local_port': P.short_if(r.get('local_interface', '')), 'neighbour': name,
                         'neighbour_port': P.short_if(r.get('neighbor_interface', '')), 'platform': _j(r.get('platform')),
                         'mgmt_ip': _j(r.get('mgmt_address') or r.get('interface_ip')), 'capabilities': _j(r.get('capabilities')),
                         'protocol': 'CDP'}
        # older IOS leaves the local port out of the LLDP detail: take it from the LLDP summary
        lldp_local = collections.defaultdict(list)
        for r in P.ntc(d, 'show lldp neighbors'):
            lldp_local[(P.neighbour_name(r.get('neighbor_name', '')).lower(), P.if_key(r.get('neighbor_interface', '')))].append(
                r.get('local_interface', ''))
        for r in P.ntc(d, 'show lldp neighbors detail'):
            if not r.get('local_interface'):
                k2 = (P.neighbour_name(r.get('neighbor_name') or '').lower(), P.if_key(r.get('neighbor_port_id') or r.get('neighbor_interface', '')))
                if lldp_local.get(k2):
                    r['local_interface'] = lldp_local[k2].pop(0)
            name = P.neighbour_name(r.get('neighbor_name') or r.get('chassis_id', ''))
            if not name:
                name = _j(r.get('chassis_id')) or _j(r.get('neighbor_description'))[:40]
            key = (P.if_key(r.get('local_interface', '')), name.lower())
            if key in seen:
                seen[key]['protocol'] = 'CDP + LLDP'
                continue
            seen[key] = {'device': d.hostname, 'local_port': P.short_if(r.get('local_interface', '')), 'neighbour': name,
                         'neighbour_port': P.short_if(r.get('neighbor_port_id') or r.get('neighbor_interface', '')),
                         'platform': _j(r.get('platform') or r.get('neighbor_description'))[:80],
                         'mgmt_ip': _j(r.get('mgmt_address')), 'capabilities': _j(r.get('capabilities')), 'protocol': 'LLDP'}
        nbrs += list(seen.values())
    by_port_nbr = collections.defaultdict(list)
    for n in nbrs:
        by_port_nbr[(n['device'], P.if_key(n['local_port']))].append(n)
    # the address the rest of the site sees each captured device on
    seen_ip = collections.defaultdict(collections.Counter)
    for n in nbrs:
        if n['neighbour'].lower() in names and n['mgmt_ip']:
            seen_ip[names[n['neighbour'].lower()].hostname][n['mgmt_ip'].split(',')[0].strip()] += 1

    # ---------------------------------------------------------------------------------------------- interfaces
    step('Interfaces', 40)
    iface_rows, trunk_rows, pc_rows, vpc_rows, poe_rows = [], [], [], [], []
    port_mode = {}                 # (device, port key) -> 'trunk' | 'access' | 'routed'
    port_pc = {}                   # (device, port key) -> Po
    stats = collections.defaultdict(collections.Counter)
    for n_dev, d in enumerate(devices):
        step('Interfaces (%s)' % d.hostname, 40 + 20 * n_dev / len(devices))
        h = d.hostname
        if d.platform == 'cisco_nxos':
            status = [{'port': r.get('port'), 'name': r.get('name', ''), 'status': r.get('status'), 'vlan_id': r.get('vlan'),
                       'duplex': r.get('duplex'), 'speed': r.get('speed'), 'type': r.get('type')}
                      for r in P.parse_fixed_table(d.output('show interfaces status'))
                      if not re.match(r'(?i)^(vlan|vl|lo|tunnel|nve)\d', r.get('port', ''))]   # SVIs: on IP interfaces
        else:
            status = P.ntc(d, 'show interfaces status')
        detail = {P.if_key(r.get('interface', '')): r for r in P.ntc(d, 'show interfaces')}
        swp = {P.if_key(r.get('interface', '')): r for r in P.ntc(d, 'show interfaces switchport')}
        trunks = {P.if_key(r['port']): r for r in P.parse_trunks(d.output('show interfaces trunk'))}
        for r in P.ntc(d, 'show etherchannel summary', 'show port-channel summary'):
            po = P.short_if(_j(r.get('bundle_name')))
            members = r.get('member_interface') or []
            mstat = r.get('member_interface_status') or []
            if isinstance(members, str):
                members = [members]
            for m in members:
                port_pc[(h, P.if_key(m))] = po
            pc_rows.append([h, po, _j(r.get('bundle_protocol')), _j(r.get('bundle_status')),
                            ', '.join('%s(%s)' % (P.short_if(m), s) if s else P.short_if(m) for m, s in zip(members, list(mstat) + [''] * len(members))),
                            len(members)])
        for r in P.ntc(d, 'show vpc brief'):
            vpc_rows.append([h, _int(r.get('id')), P.short_if(_j(r.get('port'))), _j(r.get('status'))])
        poe = {P.if_key(r.get('interface', '')): r for r in P.ntc(d, 'show power inline')}
        for r in poe.values():
            poe_rows.append([h, P.short_if(r.get('interface', '')), _j(r.get('admin_status')), _j(r.get('operational_status')),
                             _j(r.get('power')), _j(r.get('device')), _j(r.get('class')), _j(r.get('max'))])
        for t in trunks.values():
            k = P.if_key(t['port'])
            trunk_rows.append([h, t['port'], t.get('mode', ''), t.get('encapsulation', ''), t.get('status', ''),
                               _int(t.get('native_vlan', '')), t.get('allowed', ''), t.get('active', ''), t.get('forwarding', ''),
                               t.get('port_channel', '') or port_pc.get((h, k), '')])
        for s in status:
            port = P.short_if(s.get('port', ''))
            k = P.if_key(port)
            de = detail.get(k, {})
            sp = swp.get(k, {})
            st = _j(s.get('status'))
            mode = _j(sp.get('mode')) or ('trunk' if k in trunks else '')
            vlan = _j(s.get('vlan_id'))
            if vlan.lower() == 'trunk' or 'trunk' in mode.lower() or k in trunks:
                port_mode[(h, k)] = 'trunk'
            elif vlan.lower() == 'routed':
                port_mode[(h, k)] = 'routed'
            else:
                port_mode[(h, k)] = 'access'
            ns = by_port_nbr.get((h, k), [])
            pw = poe.get(k, {})
            crc = _int(de.get('crc'))
            inerr = _int(de.get('input_errors'))
            outerr = _int(de.get('output_errors'))
            flags = []
            if 'err' in st.lower():
                flags.append('err-disabled')
            if 'half' in _j(s.get('duplex')).lower():
                flags.append('half duplex')
            if isinstance(crc, int) and crc > 0:
                flags.append('CRC errors')
            stats[h]['ports'] += 1
            stats[h][st.lower()] += 1
            iface_rows.append([h, port, _j(s.get('name')) or _j(de.get('description')), st, vlan, _j(s.get('duplex')),
                               _j(s.get('speed')), _j(s.get('type')) or _j(de.get('media_type')), port_mode[(h, k)],
                               _int(sp.get('access_vlan')) if port_mode[(h, k)] == 'access' else '',
                               _int(sp.get('voice_vlan')) if _j(sp.get('voice_vlan')).lower() not in ('none', '') else '',
                               _int(trunks.get(k, {}).get('native_vlan') or (sp.get('native_vlan') if port_mode[(h, k)] == 'trunk' else '')),
                               trunks.get(k, {}).get('allowed', ''), port_pc.get((h, k), ''),
                               ', '.join(n['neighbour'] for n in ns), ', '.join(n['neighbour_port'] for n in ns),
                               _j(pw.get('power')), _j(pw.get('device')),
                               _int(de.get('mtu')), inerr, crc, outerr, _j(de.get('last_input')), ', '.join(flags)])

    # ---------------------------------------------------------------------------------------------- L2 / L3 tables
    step('VLANs, STP, addresses', 60)
    vlan_rows, vlan_seen = [], collections.defaultdict(lambda: {'names': collections.Counter(), 'devices': []})
    stp_rows, root_rows, blocked_rows = [], [], []
    ip_rows, arp_rows, mac_rows, route_rows = [], [], [], []
    mac_ip = {}
    for d in devices:
        for r in P.ntc(d, 'show ip arp'):
            if r.get('mac_address') and r.get('ip_address'):
                mac_ip.setdefault(_mac(r['mac_address']), r['ip_address'])
    root_by_vlan = collections.defaultdict(set)
    for n_dev, d in enumerate(devices):
        step('VLANs, STP, addresses (%s)' % d.hostname, 60 + 12 * n_dev / len(devices))
        h = d.hostname
        for r in (P.parse_vlans(d.output('show vlan')) or P.ntc(d, 'show vlan')):
            vid = _int(r.get('vlan_id'))
            ports = r.get('interfaces') or []
            vlan_rows.append([h, vid, _j(r.get('vlan_name')), _j(r.get('status')), len(ports) if isinstance(ports, list) else ''])
            if isinstance(vid, int) and not (1002 <= vid <= 1005):
                vlan_seen[vid]['names'][_j(r.get('vlan_name'))] += 1
                vlan_seen[vid]['devices'].append(h)
        for r in P.parse_stp_roots(d.output('show spanning-tree')):
            vnum = int(re.sub(r'\D', '', r['vlan']) or 0)
            root_rows.append([h, r['vlan'], vnum, r['protocol'], 'yes' if r['is_root'] else '', r['root_priority'],
                              r['root_address'], r['root_port'], r['bridge_priority']])
            if r['root_address']:
                root_by_vlan[vnum].add(r['root_address'])
        for r in P.ntc(d, 'show spanning-tree'):
            st = _j(r.get('status'))
            row = [h, _j(r.get('vlan_id')), P.short_if(r.get('interface', '')), _j(r.get('role')), st, _int(r.get('cost')),
                   _j(r.get('port_priority')), _j(r.get('type'))]
            stp_rows.append(row)
            if st.upper().startswith('BLK') or _j(r.get('role')).lower().startswith('altn'):
                blocked_rows.append(row)
        for r in P.ntc(d, 'show ip interface brief'):
            ip = _j(r.get('ip_address'))
            if ip and ip.lower() != 'unassigned':
                ip_rows.append([h, P.short_if(r.get('interface', '')), ip, _j(r.get('status') or r.get('link')), _j(r.get('proto')), _j(r.get('vrf'))])
        for r in P.ntc(d, 'show ip arp'):
            arp_rows.append([h, _j(r.get('ip_address')), _mac(r.get('mac_address', '')), P.short_if(_j(r.get('interface'))), _j(r.get('age'))])
        for r in P.ntc(d, 'show mac address-table'):
            mac = _mac(r.get('destination_address') or r.get('mac_address', ''))
            ports = r.get('destination_port') or r.get('ports') or []
            port = P.short_if(_j(ports[0] if isinstance(ports, list) and ports else ports))
            role = port_mode.get((h, P.if_key(port)), '')
            if port_pc.get((h, P.if_key(port))):
                role = 'port-channel member'
            if port.lower().startswith('po'):
                role = 'port-channel'
            mac_rows.append([h, _int(r.get('vlan_id')), mac, port, role, _j(r.get('type')), mac_ip.get(mac, '')])
        rs = P.parse_route_summary(d.output('show ip route summary'))
        dg = facts[h]['gateway']
        if rs or dg:
            route_rows.append([h, rs.get('connected', ''), rs.get('static', ''),
                               sum(v for k, v in rs.items() if k.startswith('ospf')) or '',
                               sum(v for k, v in rs.items() if k.startswith('eigrp')) or '',
                               sum(v for k, v in rs.items() if k.startswith('bgp')) or '',
                               rs.get('total', ''), dg])
    site_vlans = []
    for vid in sorted(vlan_seen):
        v = vlan_seen[vid]
        nm = [n for n, _ in v['names'].most_common()]
        site_vlans.append([vid, nm[0] if nm else '', len(v['devices']), 'yes' if len(nm) > 1 else '',
                           ' / '.join(nm[1:]), len(root_by_vlan.get(vid, ())), ', '.join(sorted(v['devices']))])

    # ---------------------------------------------------------------------------------------------- links
    step('Links', 72)
    links = {}
    for n in nbrs:
        far = names.get(n['neighbour'].lower())
        if not far or not n['local_port']:
            continue
        a = (n['device'], n['local_port']); b = (far.hostname, n['neighbour_port'])
        key = tuple(sorted([(a[0].lower(), P.if_key(a[1])), (b[0].lower(), P.if_key(b[1]))]))
        L = links.setdefault(key, {'a': a, 'b': b, 'protocols': set(), 'ends': set()})
        L['protocols'].update(n['protocol'].split(' + '))
        L['ends'].add(n['device'].lower())
    trunk_native = {(r[0], P.if_key(r[1])): r[5] for r in trunk_rows}
    trunk_allowed = {(r[0], P.if_key(r[1])): r[6] for r in trunk_rows}
    link_rows = []
    for L in links.values():
        (da, pa), (db, pb) = L['a'], L['b']
        ka, kb = (da, P.if_key(pa)), (db, P.if_key(pb))
        na, nb = trunk_native.get(ka, ''), trunk_native.get(kb, '')
        issues = []
        if len(L['ends']) < 2:
            issues.append('seen from one end only')
        if na != '' and nb != '' and na != nb:
            issues.append('native VLAN %s vs %s' % (na, nb))
        ma, mb = port_mode.get(ka, ''), port_mode.get(kb, '')
        if ma and mb and ma != mb:
            issues.append('%s vs %s' % (ma, mb))
        link_rows.append([da, pa, port_pc.get(ka, ''), ma, na, trunk_allowed.get(ka, ''),
                          db, pb, port_pc.get(kb, ''), mb, nb, trunk_allowed.get(kb, ''),
                          ' + '.join(sorted(L['protocols'])), 'yes' if len(L['ends']) == 2 else 'no', '; '.join(issues)])
    link_rows.sort(key=lambda r: (r[0].lower(), r[1]))

    # ---------------------------------------------------------------------------------------------- devices
    step('Devices', 80)
    dev_rows, inv_rows = [], []
    for d in devices:
        f = facts[d.hostname]
        s = stats[d.hostname]
        ips = seen_ip.get(d.hostname)
        mgmt = ips.most_common(1)[0][0] if ips else ''
        if not mgmt:
            for r in ip_rows:
                if r[0] == d.hostname and re.match(r'(Vl|mgmt|Lo)', r[1]):
                    mgmt = r[2]; break
        dev_rows.append([d.hostname, mgmt, f['platform'], f['model'], f['members'], f['serial'], f['version'], f['image'],
                         f['uptime'], f['reload'], f['location'], f['domain'], f['gateway'], s['ports'], s['connected'],
                         s['notconnect'] + s['notconnec'] + s['disabled'], s['err-disabled'],
                         sum(1 for (h, _), m in port_mode.items() if h == d.hostname and m == 'trunk'),
                         sum(1 for n in nbrs if n['device'] == d.hostname), d.captured])
        for r in f['inventory']:
            inv_rows.append([d.hostname, _j(r.get('name')), _j(r.get('descr')), _j(r.get('pid')), _j(r.get('vid')), _j(r.get('sn'))])

    nbr_rows = [[n['device'], n['local_port'], n['neighbour'], n['neighbour_port'], n['protocol'], n['platform'],
                 n['mgmt_ip'], n['capabilities'], 'yes' if n['neighbour'].lower() in names else ''] for n in nbrs]

    # ---------------------------------------------------------------------------------------------- CLI check
    step('CLI check', 88)
    order = []
    for d in devices:
        for c in d.commands:
            k = canonical(c.text)
            if k in ('login', 'enable') or k in [o[0] for o in order]:
                continue
            order.append((k, c.text))
    cli_rows = []
    problems = collections.Counter()
    LABEL = {'ok': 'ok', 'empty': 'empty', 'invalid': 'not supported', 'disabled': 'feature off', 'failed': 'FAILED', 'skipped': 'skipped'}
    for d in devices:
        got = {}
        for c in d.commands:
            k = canonical(c.text)
            prev = got.get(k)
            if prev is None or (prev != 'ok' and c.status == 'ok'):
                got[k] = c.status
        cells, bad = [], []
        for k, typed in order:
            st = got.get(k)
            lab = LABEL.get(st, 'MISSING') if st else 'MISSING'
            cells.append(lab)
            if lab in ('FAILED', 'MISSING'):
                bad.append(typed); problems[lab] += 1
        cli_rows.append([d.hostname, PLATFORM_LABEL.get(d.platform, d.platform), sum(1 for c in cells if c == 'ok'),
                         sum(1 for c in cells if c == 'FAILED'), sum(1 for c in cells if c == 'MISSING'),
                         'yes' if d.config else 'NO', ', '.join(bad)] + cells)

    # ---------------------------------------------------------------------------------------------- tables
    step('Writing', 92)
    T['Devices'] = Table('Devices', ['Hostname', 'Mgmt IP', 'Platform', 'Model', 'Stack members', 'Serial(s)', 'Version', 'Image',
                                     'Uptime', 'Last reload reason', 'SNMP location', 'Domain', 'Default gateway', 'Ports',
                                     'Connected', 'Not connected', 'Err-disabled', 'Trunks', 'Neighbours', 'Captured'], dev_rows,
                         'One row per captured device. Mgmt IP is the address its CDP/LLDP neighbours report.')
    T['Inventory'] = Table('Inventory', ['Hostname', 'Name', 'Description', 'PID', 'VID', 'Serial'], inv_rows)
    T['Interfaces'] = Table('Interfaces', ['Hostname', 'Port', 'Description', 'Status', 'VLAN', 'Duplex', 'Speed', 'Type', 'Mode',
                                           'Access VLAN', 'Voice VLAN', 'Native VLAN', 'Allowed VLANs', 'Port-channel', 'Neighbour',
                                           'Neighbour port', 'PoE W', 'PoE device', 'MTU', 'Input errors', 'CRC', 'Output errors',
                                           'Last input', 'Flags'], iface_rows,
                            'Every switch port: show interfaces status + switchport + trunk + interfaces + CDP/LLDP + PoE.')
    T['Neighbours'] = Table('Neighbours', ['Hostname', 'Local port', 'Neighbour', 'Neighbour port', 'Protocol', 'Platform', 'Mgmt IP',
                                           'Capabilities', 'Captured'], nbr_rows,
                            'CDP and LLDP, merged. Captured = the neighbour is one of the devices in this capture set.')
    T['Links'] = Table('Links', ['Device A', 'Port A', 'Po A', 'Mode A', 'Native A', 'Allowed A', 'Device B', 'Port B', 'Po B',
                                 'Mode B', 'Native B', 'Allowed B', 'Seen by', 'Both ends', 'Issues'], link_rows,
                       'Links between captured devices, each once.')
    T['Trunks'] = Table('Trunks', ['Hostname', 'Port', 'Mode', 'Encapsulation', 'Status', 'Native VLAN', 'Allowed VLANs',
                                   'Allowed + active', 'Forwarding (not pruned)', 'Port-channel'], trunk_rows)
    T['Port-channels'] = Table('Port-channels', ['Hostname', 'Port-channel', 'Protocol', 'Status', 'Members', 'Member count'], pc_rows)
    if vpc_rows:
        T['vPC'] = Table('vPC', ['Hostname', 'vPC', 'Port', 'Status'], vpc_rows)
    T['Site VLANs'] = Table('Site VLANs', ['VLAN', 'Name', 'Devices', 'Name differs', 'Other names', 'STP root bridges seen',
                                           'On devices'], site_vlans,
                            'Each VLAN once across the site. More than one STP root bridge for a VLAN means separate STP domains.')
    T['VLANs'] = Table('VLANs', ['Hostname', 'VLAN', 'Name', 'Status', 'Access ports'], vlan_rows)
    T['STP roots'] = Table('STP roots', ['Hostname', 'VLAN / instance', 'VLAN', 'Protocol', 'Is root', 'Root priority',
                                         'Root bridge', 'Root port', 'Bridge priority'], root_rows)
    T['STP blocked'] = Table('STP blocked', ['Hostname', 'VLAN', 'Port', 'Role', 'State', 'Cost', 'Priority', 'Type'], blocked_rows,
                             'Ports in blocking / alternate state.')
    T['STP ports'] = Table('STP ports', ['Hostname', 'VLAN', 'Port', 'Role', 'State', 'Cost', 'Priority', 'Type'], stp_rows)
    T['IP interfaces'] = Table('IP interfaces', ['Hostname', 'Interface', 'IP address', 'Status', 'Protocol', 'VRF'], ip_rows)
    T['Routing'] = Table('Routing', ['Hostname', 'Connected', 'Static', 'OSPF', 'EIGRP', 'BGP', 'Total routes', 'Default gateway / route'], route_rows)
    T['ARP'] = Table('ARP', ['Hostname', 'IP address', 'MAC', 'Interface', 'Age'], arp_rows)
    T['MAC table'] = Table('MAC table', ['Hostname', 'VLAN', 'MAC', 'Port', 'Port role', 'Type', 'IP (from ARP)'], mac_rows,
                           'Port role tells edge (access) entries from uplinks (trunk / port-channel).')
    T['PoE'] = Table('PoE', ['Hostname', 'Port', 'Admin', 'Oper', 'Watts', 'Device', 'Class', 'Max W'], poe_rows)
    T['CLI check'] = Table('CLI check', ['Hostname', 'Platform', 'OK', 'Failed', 'Missing', 'Config', 'Failed / missing commands']
                           + [o[1] for o in order], cli_rows,
                           '"not supported" = the platform has no such command (normal). FAILED = the collector could not capture it. '
                           'MISSING = not in the capture.')
    T['_issues'] = Table('_issues', ['Check', 'Count', 'Sheet'], [
        ['Devices captured', len(devices), 'Devices'],
        ['Commands that FAILED to capture', problems['FAILED'], 'CLI check'],
        ['Commands MISSING from captures', problems['MISSING'], 'CLI check'],
        ['Devices without a running config', sum(1 for d in devices if not d.config), 'CLI check'],
        ['Err-disabled ports', sum(1 for r in iface_rows if 'err-disabled' in r[-1]), 'Interface Info'],
        ['Half-duplex ports', sum(1 for r in iface_rows if 'half duplex' in r[-1]), 'Interface Info'],
        ['Ports with CRC errors', sum(1 for r in iface_rows if 'CRC errors' in r[-1]), 'Interface Info'],
        ['Links seen from one end only', sum(1 for r in link_rows if r[13] == 'no'), 'Links'],
        ['Native VLAN mismatches on links', sum(1 for r in link_rows if 'native VLAN' in r[14]), 'Links'],
        ['Access / trunk mismatches on links', sum(1 for r in link_rows if ' vs ' in r[14] and 'native' not in r[14]), 'Links'],
        ['VLANs with different names', sum(1 for r in site_vlans if r[3] == 'yes'), 'Site VLANs'],
        ['VLANs with more than one STP root bridge', sum(1 for r in site_vlans if isinstance(r[5], int) and r[5] > 1), 'Site VLANs'],
        ['STP blocked ports', len(blocked_rows), 'STP blocked'],
    ])
    platforms = collections.Counter((f['platform'], f['model']) for f in facts.values())
    versions = collections.Counter((f['platform'], f['version']) for f in facts.values())
    T['_platforms'] = Table('_platforms', ['Platform', 'Model', 'Devices'], [[p, m, n] for (p, m), n in platforms.most_common()])
    T['_versions'] = Table('_versions', ['Platform', 'Version', 'Devices'], [[p, v, n] for (p, v), n in sorted(versions.items(), key=lambda x: (-x[1], x[0]))])
    step('Done', 100)
    return T


# =============================================================================================================
# Excel
# =============================================================================================================
def write_xlsx(T: dict[str, Table], path: str, site: str = '', source: str = '', captured: str = '', progress=None) -> None:
    """progress(step, fraction 0-1) is called as the sheets are written (first 30%) and saved (the rest)."""
    import time as _t0
    started = _t0.time()
    total = sum(len(t.rows) * max(1, len(t.columns)) for k, t in T.items() if not k.startswith('_')) or 1
    done = 0
    def tick(step, cells=0):
        nonlocal done
        done += cells
        if progress:
            progress(step, 0.3 * min(1.0, done / total))
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table as XTable, TableStyleInfo

    NAVY = '1F3864'
    head_font = Font(bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor=NAVY)
    title_font = Font(bold=True, size=16, color=NAVY)
    note_font = Font(italic=True, size=9, color='595959')
    FILL = {'ok': PatternFill('solid', fgColor='E2EFDA'), 'not supported': PatternFill('solid', fgColor='EDEDED'),
            'feature off': PatternFill('solid', fgColor='EDEDED'), 'empty': PatternFill('solid', fgColor='FFF2CC'),
            'FAILED': PatternFill('solid', fgColor='F8CBAD'), 'MISSING': PatternFill('solid', fgColor='F8CBAD'),
            'skipped': PatternFill('solid', fgColor='EDEDED')}
    warn_fill = PatternFill('solid', fgColor='FCE4D6')

    wb = Workbook()
    ws = wb.active
    ws.title = 'Summary'

    def put(ws, r, c, v):
        cell = ws.cell(row=r, column=c, value=v)
        if isinstance(v, str) and v[:1] in ('=', '+', '-', '@') and len(v) > 1:
            cell.data_type = 's'                       # text that only looks like a formula
        return cell

    # ---- summary
    ws['A1'] = 'Site book' + (' - ' + site if site else '')
    ws['A1'].font = title_font
    ws['A2'] = 'Generated %s from %d devices%s' % (dt.datetime.now().strftime('%Y-%m-%d %H:%M'), len(T['Devices'].rows),
                                                     (', captured ' + captured) if captured else '')
    ws['A2'].font = note_font
    if source:
        ws['A3'] = 'Captures: ' + source
        ws['A3'].font = note_font
    r = 5
    def block(title, tbl, link_col=None):
        nonlocal r
        ws.cell(row=r, column=1, value=title).font = Font(bold=True, size=12, color=NAVY)
        r += 1
        for c, h in enumerate(tbl.columns, 1):
            cell = ws.cell(row=r, column=c, value=h); cell.font = head_font; cell.fill = head_fill
        r += 1
        for row in tbl.rows:
            for c, v in enumerate(row, 1):
                cell = put(ws, r, c, v)
                if link_col and c == link_col and v in T:
                    cell.hyperlink = "#'%s'!A1" % v; cell.font = Font(color='0563C1', underline='single')
            if title.startswith('Checks') and isinstance(row[1], int) and row[1] > 0 and row[0] != 'Devices captured':
                for c in range(1, 3):
                    ws.cell(row=r, column=c).fill = warn_fill
            r += 1
        r += 1
    block('Checks', T['_issues'], link_col=3)
    block('Platforms and models', T['_platforms'])
    block('Software versions', T['_versions'])
    ws.cell(row=r, column=1, value='Sheets').font = Font(bold=True, size=12, color=NAVY); r += 1
    for name, t in T.items():
        if name.startswith('_'):
            continue
        cell = ws.cell(row=r, column=1, value=name)
        cell.hyperlink = "#'%s'!A1" % name; cell.font = Font(color='0563C1', underline='single')
        ws.cell(row=r, column=2, value=len(t.rows))
        ws.cell(row=r, column=3, value=t.note).font = note_font
        r += 1
    for col, w in (('A', 42), ('B', 26), ('C', 60)):
        ws.column_dimensions[col].width = w

    # ---- data sheets
    for name, t in T.items():
        if name.startswith('_'):
            continue
        ws = wb.create_sheet(name[:31])
        top = 1
        if t.note:
            ws.cell(row=1, column=1, value=t.note).font = note_font
            top = 2
        for c, h in enumerate(t.columns, 1):
            cell = ws.cell(row=top, column=c, value=h)
            cell.font = head_font; cell.fill = head_fill
            cell.alignment = Alignment(wrap_text=True, vertical='center')
        tick('Writing %s' % name)
        for i, row in enumerate(t.rows, top + 1):
            if (i - top) % 2000 == 0:
                tick('Writing %s' % name, 2000 * len(t.columns))
            for c, v in enumerate(row, 1):
                cell = put(ws, i, c, v)
                if name == 'CLI check' and c > 7 and v in FILL:
                    cell.fill = FILL[v]
            if name in ('Interfaces', 'Links') and row[-1]:
                ws.cell(row=i, column=len(row)).fill = warn_fill
        last = top + max(1, len(t.rows))
        if t.rows:
            ref = 'A%d:%s%d' % (top, get_column_letter(len(t.columns)), last)
            xt = XTable(displayName=re.sub(r'\W', '', name) or 'T', ref=ref)
            xt.tableStyleInfo = TableStyleInfo(name='TableStyleLight9', showRowStripes=True)
            ws.add_table(xt)
        ws.freeze_panes = ws.cell(row=top + 1, column=2 if name not in ('Site VLANs',) else 1)
        # widths from the data (sampled), capped
        for c, h in enumerate(t.columns, 1):
            vals = [len(str(h))] + [len(str(row[c - 1])) for row in t.rows[:400] if c - 1 < len(row)]
            ws.column_dimensions[get_column_letter(c)].width = min(max(vals) + 2, 60 if c <= 7 else 18) if name == 'CLI check' else min(max(vals) + 2, 55)
        if name == 'CLI check':
            for c in range(8, len(t.columns) + 1):
                ws.column_dimensions[get_column_letter(c)].width = 13
                ws.cell(row=top, column=c).alignment = Alignment(text_rotation=60, vertical='bottom')
            ws.row_dimensions[top].height = 120
            ws.freeze_panes = ws.cell(row=top + 1, column=2)
        tick('Writing %s' % name, (len(t.rows) % 2000) * len(t.columns))
    if not progress:
        wb.save(path)
        return
    # saving is one long call: estimate it (about 2.2x the time taken to fill the sheets) and keep the bar moving
    import threading, time as _t
    fill_time = _t.time() - started
    stop = threading.Event()
    def creep():
        t0 = _t.time()
        while not stop.wait(0.5):
            progress('Saving the workbook', 0.3 + 0.68 * min(1.0, (_t.time() - t0) / (2.2 * fill_time + 0.5)))
    th = threading.Thread(target=creep, daemon=True)
    th.start()
    try:
        wb.save(path)
    finally:
        stop.set(); th.join()
    progress('Saved', 1.0)
