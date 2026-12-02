"""Write the NEET-style book to .xlsx (streaming, so 50,000-row MAC tables stay quick and small)."""
from __future__ import annotations

import threading
import time

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

FONT = 'Aptos Narrow'
F_BASE = Font(name=FONT, size=11)
F_TITLE = Font(name=FONT, size=14, bold=True, color='FF1F3864')
F_SECTION = Font(name=FONT, size=12, bold=True, color='FF1F3864')
F_HEAD = Font(name=FONT, size=11, bold=True)
F_SUB = Font(name=FONT, size=10, italic=True, color='FF595959')
F_KPI = Font(name=FONT, size=11, bold=True)
F_LINK = Font(name=FONT, size=11, color='FF0563C1', underline='single')
F_NOTE = Font(name=FONT, size=11, italic=True, color='FF7F6000')
FILL_SECTION = PatternFill('solid', fgColor='FFD9E1F2')
FILL_NOTE = PatternFill('solid', fgColor='FFFFF2CC')
STATUS_FILL = {'ok': 'FFC6EFCE', 'not supported': 'FFEDEDED', 'feature off': 'FFEDEDED', 'skipped': 'FFEDEDED',
               'empty': 'FFFFEB9C', 'FAILED': 'FFFFC7CE', 'MISSING': 'FFFFC7CE'}
_fills: dict = {}


def _fill(rgb):
    f = _fills.get(rgb)
    if f is None:
        f = _fills[rgb] = PatternFill('solid', fgColor=rgb)
    return f


def _safe(v):
    if isinstance(v, (list, tuple, set)):
        v = ', '.join(str(x) for x in v)
    return v


def write_book(book: dict, path: str, progress=None) -> None:
    """book: name -> Sheet (engine.neet.Sheet). progress(step, fraction 0-1)."""
    from .neet import SPEC
    wb = Workbook(write_only=True)
    try:
        wb._fonts[0] = F_BASE           # default font for the whole book, like NEET's Aptos Narrow
    except Exception:
        pass
    total = sum(len(s.grid) for s in book.values()) or 1
    done = 0
    t0 = time.time()
    for name, sh in book.items():
        ws = wb.create_sheet(title=name[:31])
        if sh.tab:
            ws.sheet_properties.tabColor = sh.tab
        if sh.hidden:
            ws.sheet_state = 'hidden'
        spec = SPEC.get(name, {})
        if spec.get('grid') is False:
            ws.sheet_view.showGridLines = False
        # widths: the reference's, else from the content
        widths = dict(sh.widths or {})
        ncols = max((len(r) for r in sh.grid), default=1)
        if not widths:
            sample = sh.grid[:300]
            for c in range(ncols):
                w = max((len(str(r[c])) for r in sample if c < len(r) and r[c] not in (None, '')), default=6)
                widths[get_column_letter(c + 1)] = min(max(8, w + 2), 60)
        for col, w in widths.items():
            ws.column_dimensions[col].width = w
        if sh.freeze:
            ws.freeze_panes = sh.freeze
        hr = sh.header_row
        hfill = _fill(spec['hfill']) if spec.get('hfill') else None
        hfont = Font(name=FONT, size=11, bold=True, color=spec.get('hcolor')) if spec.get('hcolor') else F_HEAD
        cli = name == 'CLI check'
        index_kinds = name == 'Index'
        for ri, row in enumerate(sh.grid, 1):
            mark = sh.marks.get(ri) or ('header' if hr and ri == hr else None)
            cells = []
            for ci, v in enumerate(row, 1):
                c = WriteOnlyCell(ws, value=_safe(v))
                if isinstance(c.value, str) and c.value.startswith('='):
                    c.data_type = 's'           # text, never a formula
                if ri == 1 and ci == 1 and sh.note and sh.rows:
                    c.comment = Comment(sh.note, 'Site Book')
                if mark == 'title':
                    c.font = F_TITLE
                elif mark == 'section':
                    c.font = F_SECTION
                    if index_kinds or name in ('Observations', 'Site Summary Report'):
                        c.fill = FILL_SECTION
                elif mark == 'header':
                    c.font = hfont
                    if hfill:
                        c.fill = hfill
                    if cli and ci > 7:
                        c.alignment = Alignment(text_rotation=60)
                elif mark == 'sub':
                    c.font = F_SUB
                elif mark == 'kpi':
                    c.font = F_KPI
                f = sh.fills.get((ri, ci))
                if f:
                    c.fill = _fill(f)
                if cli and ri > 1 and ci > 7 and v in STATUS_FILL:
                    c.fill = _fill(STATUS_FILL[v])
                link = sh.links.get((ri, ci))
                if link:
                    c.hyperlink = "#'%s'!A1" % link[:31]
                    c.font = F_LINK
                cells.append(c)
            ws.append(cells)
            done += 1
            if progress and done % 4000 == 0:
                progress('Writing %s' % name, 0.9 * done / total)
        if sh.note:
            nc = WriteOnlyCell(ws, value=sh.note)
            nc.font = F_NOTE
            nc.fill = FILL_NOTE
            if not sh.rows:
                ws.append([nc])
        if sh.autofilter and hr and len(sh.grid) >= hr and sh.headers:
            last = get_column_letter(max(1, len(sh.headers)))
            ws.auto_filter.ref = 'A%d:%s%d' % (hr, last, max(hr, len(sh.grid)))
    if progress:
        progress('Saving the workbook', 0.9)
    fill_time = time.time() - t0
    stop = threading.Event()

    def creep():
        s0 = time.time()
        while not stop.wait(0.5):
            if progress:
                progress('Saving the workbook', 0.9 + 0.09 * min(1.0, (time.time() - s0) / (0.12 * fill_time + 0.5)))
    th = threading.Thread(target=creep, daemon=True)
    th.start()
    try:
        wb.save(path)
    finally:
        stop.set()
        th.join()
    if progress:
        progress('Saved', 1.0)
