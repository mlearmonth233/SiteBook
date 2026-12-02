"""Read a previous site book (NEET's or Site Book's) for change tracking and carried-forward engineer columns.

Only four sheets are read: Devices and Serials, CDP Info, Command Capture Details / zz_Capture_Have, and the
run time from NEET Final Checks. Nothing in the file is executed (values only, no formulas evaluated).
"""
from __future__ import annotations

import datetime as dt
import os

from openpyxl import load_workbook

from .capture import canonical


def _rows(ws, header_row=1):
    it = ws.iter_rows(values_only=True)
    for _ in range(header_row - 1):
        next(it, None)
    hdr = [str(h).strip() if h is not None else '' for h in (next(it, None) or [])]
    for r in it:
        if r and any(v not in (None, '') for v in r):
            yield dict(zip(hdr, r))


def read_previous(path: str) -> dict:
    wb = load_workbook(path, read_only=True, data_only=True)
    names = set(wb.sheetnames)
    snap = {'name': os.path.basename(path), 'devices': {}, 'cdp': [], 'commands': {},
            'date': dt.datetime.fromtimestamp(os.path.getmtime(path)).strftime('%Y-%m-%d %H:%M:%S')}
    try:
        if 'Devices and Serials' in names:
            for r in _rows(wb['Devices and Serials']):
                host = str(r.get('Host') or '').strip()
                if host:
                    snap['devices'][host] = {k: ('' if v is None else v) for k, v in r.items()}
        if 'CDP Info' in names:
            for r in _rows(wb['CDP Info']):
                snap['cdp'].append([str(r.get(k) or '') for k in ('Host', 'Local Interface', 'Remote Interface', 'Remote Host',
                                                                 'Remote IP', 'Remote Platform')])
        cmds: dict = {}
        if 'Command Capture Details' in names:
            for r in _rows(wb['Command Capture Details']):
                h, c = r.get('Filename'), r.get('Command')
                if h and c:
                    cmds.setdefault(str(h), set()).add(canonical(str(c)))
        if not cmds and 'zz_Capture_Have' in names:
            for r in _rows(wb['zz_Capture_Have']):
                h, have = r.get('Host'), str(r.get('Have') or '')
                if h and have:
                    parts = have.split('|')[2:]           # kind | file | commands...
                    cmds[str(h)] = {canonical(p) for p in parts if p.strip()}
        snap['commands'] = {h: sorted(v) for h, v in cmds.items()}
        if 'NEET Final Checks' in names:
            for r in wb['NEET Final Checks'].iter_rows(min_row=1, max_row=3, values_only=True):
                if r and r[0] == 'Run Time' and r[1]:
                    snap['date'] = str(r[1])[:19]
    finally:
        wb.close()
    return snap
