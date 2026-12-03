"""Read a low-level design workbook (LLD): the equipment list with each device's cabinet (Physical Location),
power feeds and role, plus the site name and address for title blocks. Contacts are not read.

The Equipment sheet is found by its header row (Hostname, Platform, Role, Physical Location ...). Sections start
with a title row (e.g. 'MDF 1', 'IDF-B  1'); 'Totals', 'No PDU Info' and repeated header rows are skipped, and
reading stops at the summary tables ('Device Counts ...', 'Power Supplies By Device ...').
"""
from __future__ import annotations

import os
import re

from openpyxl import load_workbook

COLS = {'host': ('hostname', 'host', 'device name'), 'pid': ('platform', 'pid', 'model'), 'role': ('role', 'function'),
        'location': ('physical location', 'location', 'cabinet', 'rack location'), 'interface': ('interface', 'mgmt interface'),
        'ip': ('ip', 'ip address', 'mgmt ip'), 'pdu_a': ('pdu a',), 'pdu_b': ('pdu b',), 'pdu_c': ('pdu c',),
        'watts': ('power supply', 'power', 'psu'), 'avocent': ('avocent', 'console'), 'project': ('project',),
        'new_host': ('new host', 'new hostname'), 'new_pid': ('new pid',), 'new_ip': ('new ip',), 'ru': ('ru', 'rack unit', 'u position')}
SITE_KEYS = {'company': ('company name',), 'code': ('site code',), 'name': ('site name',), 'street': ('site street address', 'street address', 'address'),
             'city': ('site city', 'city'), 'zip': ('site post / zip code', 'post / zip code', 'zip code', 'post code'),
             'country': ('site country', 'country')}
_STOP = re.compile(r'^(Device Counts|Power Supplies By Device|Device Totals|Summary)\b', re.I)
_SKIP = re.compile(r'^(Hostname|Totals?|No PDU Info|Total)\b', re.I)


def _s(v) -> str:
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _header_map(row) -> dict:
    cells = [_s(c).lower() for c in row]
    out = {}
    for key, names in COLS.items():
        for i, c in enumerate(cells):
            if c in names and key not in out:
                out[key] = i
    return out


def read_lld(path: str) -> dict:
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        site = {}
        if 'Site Information' in wb.sheetnames:
            for r in wb['Site Information'].iter_rows(min_row=1, max_row=40, values_only=True):
                vals = [_s(c) for c in r]
                for i, c in enumerate(vals[:-1]):
                    lc = c.lower().rstrip(':')
                    for key, names in SITE_KEYS.items():
                        if key not in site and (lc in names or (key == 'code' and lc.endswith('site code'))) and vals[i + 1]:
                            site[key] = vals[i + 1]
        equip, sheet_name = [], ''
        for ws in wb.worksheets:
            rows = ws.iter_rows(values_only=True)
            cols = None
            for r in rows:
                h = _header_map(r)
                if 'host' in h and 'location' in h and ('pid' in h or 'role' in h):
                    cols = h
                    break
            if not cols:
                continue
            sheet_name = ws.title
            area = ''
            for n, r in enumerate(rows, 2):
                get = lambda k: _s(r[cols[k]]) if k in cols and cols[k] < len(r) else ''
                host = get('host')
                if not host:
                    continue
                if _STOP.match(host):
                    break
                if _SKIP.match(host):
                    continue
                others = [get(k) for k in ('pid', 'role', 'location', 'interface', 'ip', 'pdu_a', 'pdu_b', 'watts')]
                if not any(others):
                    area = re.sub(r'\s+', ' ', host)       # a section title
                    continue
                if ' ' in host and not get('pid') and not get('ip'):
                    continue
                watts = get('watts')
                try:
                    watts = int(float(watts)) if watts else 0
                except ValueError:
                    watts = 0
                pid = get('pid')
                equip.append({'host': host, 'pid': pid, 'role': get('role'), 'location': re.sub(r'\s+', ' ', get('location')),
                              'area': area, 'interface': get('interface'), 'ip': get('ip'), 'pdu_a': get('pdu_a'), 'pdu_b': get('pdu_b'),
                              'pdu_c': get('pdu_c'), 'watts': watts, 'project': get('project'), 'new_host': get('new_host'),
                              'new_pid': get('new_pid'), 'new_ip': get('new_ip'), 'ru': get('ru'), 'row': n})
            if equip:
                break
    finally:
        wb.close()
    return {'file': os.path.basename(path), 'sheet': sheet_name, 'site': site, 'equipment': equip}


def site_title(lld: dict, fallback: str = '') -> tuple[str, str]:
    """('Company - code name', 'street, city - zip') for title blocks"""
    s = (lld or {}).get('site') or {}
    who = ' - '.join(x for x in (s.get('company', ''), ' '.join(x for x in (s.get('code', ''), s.get('name', '')) if x)) if x)
    addr = ', '.join(x for x in (s.get('street', ''), s.get('city', '')) if x)
    if s.get('zip'):
        addr = ('%s - %s' % (addr, s['zip'])) if addr else s['zip']
    if s.get('country') and addr:
        addr += ', ' + s['country']
    return who or fallback, addr
