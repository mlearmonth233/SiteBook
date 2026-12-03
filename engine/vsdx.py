"""Build Visio drawings from your own template (.vsdx/.vstx) and stencils (.vssx/.vssm).

Masters (shapes) are copied out of the stencils into the drawing with their images and styles, then dropped on
pages as real master instances, so they behave like shapes dragged from the stencil (shape data, text fields,
connection points). Stencil macros (vbaProject.bin) are never opened or run, and never copied into the output.

Visio stores the last calculated value of every cell next to its formula. Instances here carry the values a
viewer needs (positions, sizes, field text) so the drawing looks right before Visio recalculates, and the
formulas so it keeps behaving once Visio does.
"""
from __future__ import annotations

import io
import math
import os
import re
import zipfile
from xml.sax.saxutils import escape

NS = 'http://schemas.microsoft.com/office/visio/2012/main'
NS_R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
REL_MASTER = 'http://schemas.microsoft.com/visio/2010/relationships/master'
REL_MASTERS = 'http://schemas.microsoft.com/visio/2010/relationships/masters'
REL_PAGE = 'http://schemas.microsoft.com/visio/2010/relationships/page'
CT_MASTER = 'application/vnd.ms-visio.master+xml'
CT_PAGE = 'application/vnd.ms-visio.page+xml'
MEDIA_CT = {'png': 'image/png', 'emf': 'image/x-emf', 'wmf': 'image/x-wmf', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
            'gif': 'image/gif', 'bmp': 'image/bmp', 'tif': 'image/tiff', 'tiff': 'image/tiff', 'svg': 'image/svg+xml',
            'bin': 'application/vnd.openxmlformats-officedocument.oleObject'}
GEOM_CELLS = ('PinX', 'PinY', 'Width', 'Height', 'LocPinX', 'LocPinY', 'Angle', 'FlipX', 'FlipY',
              'BeginX', 'BeginY', 'EndX', 'EndY', 'TxtPinX', 'TxtPinY', 'TxtWidth', 'TxtHeight', 'TxtLocPinX', 'TxtLocPinY')


def _x(v) -> str:
    return escape(str(v if v is not None else ''), {"'": '&apos;', '"': '&quot;'})


def _num(v) -> str:
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, (int, float)):
        s = ('%.10f' % float(v)).rstrip('0').rstrip('.')
        return '0' if s in ('-0', '') else s
    return str(v)


def _unescape(s: str) -> str:
    return s.replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"').replace('&apos;', "'").replace('&amp;', '&')


def _rels(text: str) -> list[tuple[str, str, str]]:
    """[(Id, Type, Target)] from a .rels part (either quote style)"""
    out = []
    for m in re.finditer(r'<Relationship\b([^>]*)/?>', text):
        a = dict(re.findall(r'(\w+)=["\']([^"\']*)["\']', m.group(1)))
        out.append((a.get('Id', ''), a.get('Type', ''), a.get('Target', '')))
    return out


def _rels_xml(rels) -> str:
    return ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>"
            + ''.join("<Relationship Id='%s' Type='%s' Target='%s'/>" % (i, t, _x(g)) for i, t, g in rels) + '</Relationships>')


def _attr(attrs: str, name: str) -> str | None:
    m = re.search(r"\b%s=['\"]([^'\"]*)['\"]" % name, attrs)
    return _unescape(m.group(1)) if m else None


def _top_shapes(body: str):
    """[(id, attrs, inner xml)] for the shapes at this level of a <Shapes> body"""
    out, i = [], 0
    start = re.compile(r"<Shape\b([^>]*?)(/?)>")
    tag = re.compile(r"<Shape\b[^>]*?/>|<Shape\b[^>]*>|</Shape>")
    while True:
        m = start.search(body, i)
        if not m:
            break
        attrs = m.group(1)
        sid = _attr(attrs, 'ID') or ''
        if m.group(2) == '/':
            out.append((sid, attrs, ''))
            i = m.end()
            continue
        depth, j = 1, m.end()
        while depth:
            t = tag.search(body, j)
            if not t:
                break
            s = t.group(0)
            if s.startswith('</'):
                depth -= 1
            elif not s.endswith('/>'):
                depth += 1
            j = t.end()
        out.append((sid, attrs, body[m.end():j - len('</Shape>')]))
        i = j
    return out


def _children(inner: str) -> str | None:
    """the <Shapes> body directly inside a shape's inner xml"""
    i = inner.find('<Shapes>')
    if i < 0:
        return None
    j = inner.rfind('</Shapes>')
    return inner[i + len('<Shapes>'):j] if j > i else None


def _strip_children(inner: str) -> str:
    i = inner.find('<Shapes>')
    if i < 0:
        return inner
    j = inner.rfind('</Shapes>')
    return inner[:i] + inner[j + len('</Shapes>'):]


class MShape:
    """one shape of a master, with its cached cells (values and formulas)"""

    def __init__(self, sid, attrs, inner, parent=None):
        self.id = sid
        self.attrs = attrs
        self.parent = parent
        own = _strip_children(inner)
        self.own = own
        self.type = _attr(attrs, 'Type') or 'Shape'
        self.name = _attr(attrs, 'NameU') or ''
        self.cells = {}
        for m in re.finditer(r"<Cell N='(\w+)' V='([^']*)'(?: U='\w+')?(?: F='([^']*)')?", own.split('<Section', 1)[0]):
            self.cells[m.group(1)] = (m.group(2), _unescape(m.group(3)) if m.group(3) else None)
        self.user, self.props, self.prop_f = {}, {}, {}
        for sec, store in (('User', self.user), ('Property', self.props)):
            for s in re.finditer(r"<Section N='%s'>(.*?)</Section>" % sec, own, re.S):
                for r in re.finditer(r"<Row N='([^']+)'[^>]*>(.*?)</Row>", s.group(1), re.S):
                    v = re.search(r"<Cell N='Value' V='([^']*)'(?: U='\w+')?(?: F='([^']*)')?", r.group(2))
                    lab = re.search(r"<Cell N='Label' V='([^']*)'", r.group(2))
                    store[r.group(1)] = _unescape(v.group(1)) if v else ''
                    if sec == 'Property' and lab:
                        store.setdefault('__labels__', {})[r.group(1)] = _unescape(lab.group(1))
                    if sec == 'Property' and v and v.group(2):
                        self.prop_f[r.group(1)] = _unescape(v.group(2))
        self.conns = []
        for s in re.finditer(r"<Section N='Connection'>(.*?)</Section>", own, re.S):
            for r in re.finditer(r"<Row T='Connection' IX='(\d+)'>(.*?)</Row>", s.group(1), re.S):
                x = re.search(r"<Cell N='X' V='([^']*)'", r.group(2))
                y = re.search(r"<Cell N='Y' V='([^']*)'", r.group(2))
                self.conns.append((int(r.group(1)), float(x.group(1)) if x else 0.0, float(y.group(1)) if y else 0.0))
        self.fields = []
        for s in re.finditer(r"<Section N='Field'>(.*?)</Section>", own, re.S):
            for r in re.finditer(r"<Row IX='(\d+)'>(.*?)</Row>", s.group(1), re.S):
                v = re.search(r"<Cell N='Value' V='([^']*)'(?: U='(\w+)')?(?: F='([^']*)')?", r.group(2))
                if v:
                    self.fields.append((int(r.group(1)), _unescape(v.group(1)), v.group(2) or '', _unescape(v.group(3) or '')))
        t = re.search(r'<Text>(.*?)</Text>', own, re.S)
        self.text = t.group(1) if t else None
        body = _children(inner)
        self.kids = [MShape(a, b, c, self) for a, b, c in _top_shapes(body)] if body else []

    def v(self, cell, default=0.0) -> float:
        c = self.cells.get(cell)
        try:
            return float(c[0]) if c else default
        except ValueError:
            return default

    def f(self, cell) -> str | None:
        c = self.cells.get(cell)
        return c[1] if c else None

    def walk(self):
        yield self
        for k in self.kids:
            yield from k.walk()

    @property
    def is1d(self) -> bool:
        return 'BeginX' in self.cells and 'EndX' in self.cells

    def plain_text(self) -> str:
        return re.sub(r'<[^>]+>', '', _unescape(self.text or '')).strip()


def _xf(cells, lx, ly):
    """a point in a shape's local coordinates -> its parent's coordinates"""
    px, py, lpx, lpy = cells['PinX'], cells['PinY'], cells['LocPinX'], cells['LocPinY']
    a = cells.get('Angle', 0.0)
    dx, dy = lx - lpx, ly - lpy
    if cells.get('FlipX'):
        dx = -dx
    if cells.get('FlipY'):
        dy = -dy
    ca, sa = math.cos(a), math.sin(a)
    return px + dx * ca - dy * sa, py + dx * sa + dy * ca


def _geom(s: MShape) -> dict:
    return {k: s.v(k) for k in ('PinX', 'PinY', 'Width', 'Height', 'LocPinX', 'LocPinY', 'Angle', 'FlipX', 'FlipY')}


def _lin(formula: str | None, env: dict, own: tuple) -> float | None:
    """value of a size formula of the simple kinds masters use: Width*k, Sheet.5!Height*k, GUARD(...), k"""
    if not formula:
        return None
    f = formula.strip()
    m = re.match(r'^GUARD\((.*)\)$', f)
    if m:
        f = m.group(1).strip()
    m = re.match(r'^(?:Sheet\.(\d+)!)?(Width|Height)\s*\*\s*(-?[\d.]+(?:E-?\d+)?)$', f, re.I)
    if m:
        w, h = env.get(m.group(1), own) if m.group(1) else own
        return (w if m.group(2) == 'Width' else h) * float(m.group(3))
    m = re.match(r'^(?:Sheet\.(\d+)!)?(Width|Height)\s*/\s*(-?[\d.]+)$', f, re.I)
    if m:
        w, h = env.get(m.group(1), own) if m.group(1) else own
        return (w if m.group(2) == 'Width' else h) / float(m.group(3))
    m = re.match(r'^(?:Sheet\.(\d+)!)?(Width|Height)$', f, re.I)
    if m:
        w, h = env.get(m.group(1), own) if m.group(1) else own
        return w if m.group(2) == 'Width' else h
    return None


class Stencil:
    """a .vssx/.vssm/.vsdx read as a library of masters (by name). Macros are ignored."""

    def __init__(self, path: str):
        self.path = path
        self.name = os.path.basename(path)
        with zipfile.ZipFile(path) as z:
            self.parts = {n: z.read(n) for n in z.namelist() if not n.lower().endswith('vbaproject.bin')}
        self.masters = {}             # NameU -> (master element xml, part name)
        t = self.text('visio/masters/masters.xml')
        rels = {i: g for i, _, g in _rels(self.text('visio/masters/_rels/masters.xml.rels'))}
        for m in re.finditer(r'<Master\b.*?</Master>', t, re.S):
            el = m.group(0)
            nm = _attr(el.split('>', 1)[0], 'NameU')
            rid = re.search(r"r:id=['\"](rId\d+)['\"]", el)
            if nm is not None and rid and rid.group(1) in rels:
                self.masters.setdefault(nm, (el, 'visio/masters/' + rels[rid.group(1)]))
        self.styles = {}              # id -> (NameU, element xml)
        doc = self.text('visio/document.xml')
        for m in re.finditer(r"<StyleSheet\b.*?</StyleSheet>", doc, re.S):
            head = m.group(0).split('>', 1)[0]
            sid, nm = _attr(head, 'ID'), _attr(head, 'NameU')
            if sid is not None:
                self.styles[sid] = (nm or '', m.group(0))

    def text(self, name: str) -> str:
        b = self.parts.get(name)
        return b.decode('utf-8') if b else ''

    def find(self, name: str) -> str | None:
        """the master's real name: exact, else ignoring case and spacing"""
        if name in self.masters:
            return name
        key = re.sub(r'\s+', ' ', name).strip().lower()
        for n in self.masters:
            if re.sub(r'\s+', ' ', n).strip().lower() == key:
                return n
        return None


_THEME_F = re.compile(r"\s+F=(['\"])(?:[^'\"]*?THEME(?:VAL|GUARD)\b[^'\"]*)\1")


class Master:
    def __init__(self, mid, name, xml):
        self.id, self.name = mid, name
        body = _children(xml) or ''
        tops = _top_shapes(body)
        self.tops = [MShape(a, b, c) for a, b, c in tops]
        self.by_id = {s.id: s for t in self.tops for s in t.walk()}
        cx = re.search(r'<Connects>(.*?)</Connects>', xml, re.S)
        self.connects = [dict(re.findall(r"(\w+)='([^']*)'", c)) for c in re.findall(r'<Connect\b([^>]*)/>', cx.group(1))] if cx else []

    def top(self, part=None) -> MShape:
        if part is None:
            return self.tops[0]
        return self.by_id[str(part)]

    def size(self, part=None):
        t = self.top(part)
        return t.v('Width'), t.v('Height')

    def extent(self, part=None):
        """bounding box of the shape and its parts, relative to its pin: (x0, y0, x1, y1)"""
        t = self.top(part)
        pts = []

        def corners(s, chain):
            w, h = s.v('Width'), s.v('Height')
            for lx, ly in ((0, 0), (w, 0), (w, h), (0, h)):
                x, y = lx, ly
                for g in chain:
                    x, y = _xf(g, x, y)
                pts.append((x, y))
            for k in s.kids:
                if k.type in ('Foreign', 'Group', 'Shape') and k.v('Width') > 0:
                    corners(k, [_geom(k)] + chain)
        g0 = _geom(t)
        corners(t, [g0])
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        px, py = g0['PinX'], g0['PinY']
        return min(xs) - px, min(ys) - py, max(xs) - px, max(ys) - py


class Drawing:
    """a drawing opened from a template; masters come from the template or are imported from stencils"""

    def __init__(self, template: str, keep_pages: bool = True):
        with zipfile.ZipFile(template) as z:
            self.parts = {n: z.read(n) for n in z.namelist() if not n.lower().endswith('vbaproject.bin')}
        self._imported = {}           # (stencil path, NameU) -> master ID
        self.masters = {}             # master ID -> Master
        self.by_name = {}             # NameU -> master ID (template's own and imported)
        self.pages = []
        self.tpages = []              # template pages opened or copied for filling
        self._ct_fix_macro()
        if not keep_pages:
            self._drop_pages()
        doc_masters = self.text('visio/masters/masters.xml')
        ids = [int(i) for i in re.findall(r"<Master\b[^>]*\bID=['\"](\d+)['\"]", doc_masters)]
        self.next_master = max(ids or [0]) + 1
        rels = {i: g for i, _, g in _rels(self.text('visio/masters/_rels/masters.xml.rels'))}
        for m in re.finditer(r'<Master\b.*?</Master>', doc_masters, re.S):
            head = m.group(0).split('>', 1)[0]
            nm, mid = _attr(head, 'NameU'), _attr(head, 'ID')
            rid = re.search(r"r:id=['\"](rId\d+)['\"]", m.group(0))
            if nm is not None and mid and rid and rid.group(1) in rels:
                self.by_name.setdefault(nm, int(mid))
                self.masters[int(mid)] = Master(int(mid), nm, self.text('visio/masters/' + rels[rid.group(1)]))

    # ---------------------------------------------------------------------------------------- package helpers
    def text(self, name):
        b = self.parts.get(name)
        return b.decode('utf-8') if b else ''

    def put(self, name, data):
        self.parts[name] = data.encode('utf-8') if isinstance(data, str) else data

    def _unique(self, folder, stem, ext):
        i = 1
        while True:
            n = '%s/%s%d.%s' % (folder, stem, i, ext)
            if n not in self.parts:
                return n
            i += 1

    def _content_type(self, part=None, ct=None, ext=None):
        t = self.text('[Content_Types].xml')
        if part and ("PartName='/%s'" % part) not in t and ('PartName="/%s"' % part) not in t:
            t = t.replace('</Types>', "<Override PartName='/%s' ContentType='%s'/></Types>" % (part, ct))
        if ext and not re.search(r"Extension=['\"]%s['\"]" % re.escape(ext), t, re.I):
            t = t.replace('</Types>', "<Default Extension='%s' ContentType='%s'/></Types>" % (ext, MEDIA_CT.get(ext.lower(), 'application/octet-stream')))
        self.put('[Content_Types].xml', t)

    def _ct_fix_macro(self):
        """the output is a plain drawing: no macros, not a template"""
        t = self.text('[Content_Types].xml')
        t = re.sub(r"<Override[^>]*vbaProject[^>]*/>", '', t)
        for k in ('application/vnd.ms-visio.drawing.macroEnabled.main+xml', 'application/vnd.ms-visio.template.main+xml',
                  'application/vnd.ms-visio.template.macroEnabled.main+xml', 'application/vnd.ms-visio.stencil.main+xml',
                  'application/vnd.ms-visio.stencil.macroEnabled.main+xml'):
            t = t.replace(k, 'application/vnd.ms-visio.drawing.main+xml')
        self.put('[Content_Types].xml', t)
        r = self.text('visio/_rels/document.xml.rels')
        if 'vbaProject' in r:
            self.put('visio/_rels/document.xml.rels', _rels_xml([x for x in _rels(r) if 'vbaProject' not in x[2]]))

    def _drop_pages(self):
        for n in [n for n in self.parts if re.match(r'visio/pages/(_rels/)?page\d+\.xml(\.rels)?$', n)]:
            del self.parts[n]
        pages = self.text('visio/pages/pages.xml') or (
            "<?xml version='1.0' encoding='utf-8' ?>\n<Pages xmlns='%s' xmlns:r='%s' xml:space='preserve'></Pages>" % (NS, NS_R))
        self.put('visio/pages/pages.xml', re.sub(r'<Page\b.*?</Page>', '', pages, flags=re.S))
        self.put('visio/pages/_rels/pages.xml.rels', _rels_xml([]))
        t = self.text('[Content_Types].xml')
        self.put('[Content_Types].xml', re.sub(r"<Override PartName=['\"]/visio/pages/page\d+\.xml['\"][^>]*/>", '', t))
        w = self.text('visio/windows.xml')
        if w:
            self.put('visio/windows.xml', re.sub(r"<Window\b[^>]*WindowType=['\"]Drawing['\"].*?</Window>", '', w, flags=re.S))

    # ---------------------------------------------------------------------------------------- styles
    def _doc_styles(self):
        doc = self.text('visio/document.xml')
        out = {}
        for m in re.finditer(r"<StyleSheet\b[^>]*>", doc):
            sid, nm = _attr(m.group(0), 'ID'), _attr(m.group(0), 'NameU')
            if sid is not None and nm is not None:
                out[nm] = sid
        return out

    def _map_style(self, st: Stencil, sid: str, memo: dict) -> str:
        """the drawing's style id for a stencil style (same name), adding the style if the drawing lacks it"""
        if sid in memo:
            return memo[sid]
        if sid not in st.styles:
            memo[sid] = '0'
            return '0'
        name, el = st.styles[sid]
        have = self._doc_styles()
        if name in have:
            memo[sid] = have[name]
            return have[name]
        doc = self.text('visio/document.xml')
        new = str(max([int(i) for i in re.findall(r"<StyleSheet\b[^>]*\bID=['\"](\d+)['\"]", doc)] or [0]) + 1)
        memo[sid] = new
        head, rest = el.split('>', 1)
        head = re.sub(r"\bID=['\"]\d+['\"]", "ID='%s'" % new, head, count=1)
        head = re.sub(r"\b(LineStyle|FillStyle|TextStyle)=['\"](\d+)['\"]",
                      lambda m: "%s='%s'" % (m.group(1), self._map_style(st, m.group(2), memo)), head)
        el2 = _THEME_F.sub('', head + '>' + rest)
        doc = self.text('visio/document.xml')
        self.put('visio/document.xml', doc.replace('</StyleSheets>', el2 + '</StyleSheets>', 1))
        return new

    # ---------------------------------------------------------------------------------------- masters
    def master(self, stencil: Stencil | None, name: str) -> int:
        """the master ID for a shape: the template's own master of that name, else imported from the stencil"""
        if name in self.by_name:                        # the template's own master of that name wins
            return self.by_name[name]
        if stencil is None:
            raise KeyError('The template has no shape named %r' % name)
        real = stencil.find(name)
        if real is None:
            raise KeyError('%s has no shape named %r' % (stencil.name, name))
        key = (stencil.path, real)
        if key in self._imported:
            return self._imported[key]
        if real in self.by_name:
            self._imported[key] = self.by_name[real]
            return self.by_name[real]
        el, part = stencil.masters[real]
        xml = stencil.text(part)
        mid = self.next_master
        self.next_master += 1
        new_part = self._unique('visio/masters', 'master', 'xml')
        memo = {}
        restyle = lambda m: "%s='%s'" % (m.group(1), self._map_style(stencil, m.group(2), memo))
        xml = re.sub(r"\b(LineStyle|FillStyle|TextStyle)=['\"](\d+)['\"]", restyle, xml)
        xml = _THEME_F.sub('', xml)              # keep the stencil's stored colours: the template may have no theme
        rel_name = part.replace('visio/masters/', 'visio/masters/_rels/') + '.rels'
        new_rels = []
        for rid, typ, target in _rels(stencil.text(rel_name)):
            src = os.path.normpath(os.path.join('visio/masters', target)).replace('\\', '/')
            if src not in stencil.parts:
                continue
            folder, base = src.rsplit('/', 1)
            stem, ext = (base.rsplit('.', 1) + [''])[:2]
            stem = re.sub(r'\d+$', '', stem) or 'image'
            dst = self._unique(folder, stem, ext or 'bin')
            self.parts[dst] = stencil.parts[src]
            if ext:
                self._content_type(ext=ext)
            src_rel = folder + '/_rels/' + base + '.rels'
            if src_rel in stencil.parts:
                self.parts[dst.rsplit('/', 1)[0] + '/_rels/' + dst.rsplit('/', 1)[1] + '.rels'] = stencil.parts[src_rel]
            new_rels.append((rid, typ, '../' + dst.split('visio/', 1)[1]))
        self.put(new_part, xml)
        if new_rels:
            self.put(new_part.replace('visio/masters/', 'visio/masters/_rels/') + '.rels', _rels_xml(new_rels))
        self._content_type(part=new_part, ct=CT_MASTER)
        mrels_name = 'visio/masters/_rels/masters.xml.rels'
        mx = self.text('visio/masters/masters.xml')
        if not mx:
            mx = "<?xml version='1.0' encoding='utf-8' ?>\n<Masters xmlns='%s' xmlns:r='%s' xml:space='preserve'></Masters>" % (NS, NS_R)
            self._content_type(part='visio/masters/masters.xml', ct='application/vnd.ms-visio.masters+xml')
            drels = _rels(self.text('visio/_rels/document.xml.rels'))
            drels.append(('rId%d' % (len(drels) + 100), REL_MASTERS, 'masters/masters.xml'))
            self.put('visio/_rels/document.xml.rels', _rels_xml(drels))
        mrels = _rels(self.text(mrels_name))
        rid = 'rId%d' % (max([int(i[3:]) for i, _, _ in mrels if i.startswith('rId') and i[3:].isdigit()] or [0]) + 1)
        mrels.append((rid, REL_MASTER, new_part.split('visio/masters/', 1)[1]))
        self.put(mrels_name, _rels_xml(mrels))
        head, rest = el.split('>', 1)
        head = re.sub(r"\bID=['\"]\d+['\"]", "ID='%d'" % mid, head, count=1)
        rest = re.sub(r"r:id=['\"]rId\d+['\"]", "r:id='%s'" % rid, rest)
        entry = re.sub(r"\b(LineStyle|FillStyle|TextStyle)=['\"](\d+)['\"]", restyle, head + '>' + rest)
        entry = _THEME_F.sub('', entry)
        self.put('visio/masters/masters.xml', mx.replace('</Masters>', entry + '</Masters>'))
        self._imported[key] = mid
        self.by_name[real] = mid
        self.masters[mid] = Master(mid, real, xml)
        return mid

    def find_master(self, stencils, *names) -> int | None:
        """the first of these shape names found in the template or the stencils (None if none)"""
        for n in names:
            if n in self.by_name:
                return self.by_name[n]
            for st in stencils:
                if st is not None and st.find(n):
                    return self.master(st, n)
        return None

    # ---------------------------------------------------------------------------------------- pages
    def add_page(self, name: str, width: float, height: float, user: dict | None = None) -> 'Page':
        pg = Page(self, self._page_name(name), width, height)
        pg.user = dict(user or {})
        self.pages.append(pg)
        return pg

    def _page_name(self, name):
        name = re.sub(r'[\\/:*?"<>|\[\]]', '-', name).strip()[:60] or 'Page'
        have = {p.name.lower() for p in self.pages} | {
            _unescape(n).lower() for n in re.findall(r"<Page\b[^>]*\bNameU=['\"]([^'\"]*)['\"]", self.text('visio/pages/pages.xml'))}
        base, i = name, 2
        while name.lower() in have:
            name = '%s (%d)' % (base, i)
            i += 1
        return name

    def prune(self) -> None:
        """drop the template's masters that no page uses, and any image nothing refers to any more"""
        used = set()
        for n, b in list(self.parts.items()):
            if re.match(r'visio/pages/page\d+\.xml$', n):
                used.update(int(i) for i in re.findall(rb"\bMaster=['\"](\d+)['\"]", b))
        for pg in self.pages:
            used.update(int(i) for i in re.findall(r"\bMaster='(\d+)'", ''.join(pg.shapes)))
        mx = self.text('visio/masters/masters.xml')
        if not mx:
            return
        mrels_name = 'visio/masters/_rels/masters.xml.rels'
        mrels = _rels(self.text(mrels_name))
        by_rid = {i: g for i, _, g in mrels}
        keep_rels, drop_parts = [], []
        for m in list(re.finditer(r'<Master\b.*?</Master>', mx, re.S)):
            mid = int(_attr(m.group(0).split('>', 1)[0], 'ID') or -1)
            if mid in used:
                continue
            rid = re.search(r"r:id=['\"](rId\d+)['\"]", m.group(0))
            mx = mx.replace(m.group(0), '')
            if rid and rid.group(1) in by_rid:
                drop_parts.append('visio/masters/' + by_rid[rid.group(1)])
                mrels = [r for r in mrels if r[0] != rid.group(1)]
            self.masters.pop(mid, None)
            for k, v in list(self.by_name.items()):
                if v == mid:
                    del self.by_name[k]
        self.put('visio/masters/masters.xml', mx)
        self.put(mrels_name, _rels_xml(mrels))
        ct = self.text('[Content_Types].xml')
        for p in drop_parts:
            self.parts.pop(p, None)
            self.parts.pop(p.replace('visio/masters/', 'visio/masters/_rels/') + '.rels', None)
            ct = re.sub(r"<Override PartName=['\"]/%s['\"][^>]*/>" % re.escape(p), '', ct)
        self.put('[Content_Types].xml', ct)
        # anything under media/ or embeddings/ that no relationship points at any more
        targets = set()
        for n, b in self.parts.items():
            if n.endswith('.rels'):
                base = n.replace('_rels/', '').rsplit('/', 1)[0]
                for _, _, g in _rels(b.decode('utf-8', 'replace')):
                    targets.add(os.path.normpath(os.path.join(base, g)).replace('\\', '/'))
        for n in [n for n in self.parts if re.match(r'visio/(media|embeddings)/', n)]:
            if n not in targets:
                del self.parts[n]
                self.parts.pop(n.rsplit('/', 1)[0] + '/_rels/' + n.rsplit('/', 1)[1] + '.rels', None)

    def save(self, path: str, prune: bool = True) -> None:
        if self.tpages:
            write_template_pages(self)
            self.tpages = []
        if prune:
            self.prune()
        pages = self.text('visio/pages/pages.xml')
        prels = _rels(self.text('visio/pages/_rels/pages.xml.rels'))
        next_pid = max([int(i) for i in re.findall(r"<Page\b[^>]*\bID=['\"](\d+)['\"]", pages)] or [-1]) + 1
        for pg in self.pages:
            part = self._unique('visio/pages', 'page', 'xml')
            self.put(part, pg.xml())
            rel = pg.rels_xml()
            if rel:
                self.put(part.replace('visio/pages/', 'visio/pages/_rels/') + '.rels', rel)
            self._content_type(part=part, ct=CT_PAGE)
            rid = 'rId%d' % (max([int(i[3:]) for i, _, _ in prels if i[3:].isdigit()] or [0]) + 1)
            prels.append((rid, REL_PAGE, part.split('visio/pages/', 1)[1]))
            pages = pages.replace('</Pages>', pg.page_element(next_pid, rid) + '</Pages>')
            next_pid += 1
        self.put('visio/pages/pages.xml', pages)
        self.put('visio/pages/_rels/pages.xml.rels', _rels_xml(prels))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for n in ['[Content_Types].xml'] + sorted(n for n in self.parts if n != '[Content_Types].xml'):
                z.writestr(n, self.parts[n])
        tmp = path + '.part'
        with open(tmp, 'wb') as f:
            f.write(buf.getvalue())
        os.replace(tmp, path)


def _cell(name, value, formula=None, unit=None) -> str:
    v = _num(value) if isinstance(value, (int, float)) else _x(value)
    return "<Cell N='%s' V='%s'%s%s/>" % (name, v, (" U='%s'" % unit) if unit else '', (" F='%s'" % _x(formula)) if formula else '')


def _rowname(s: str) -> str:
    s = re.sub(r'\W', '_', s.strip())
    return s if s and not s[0].isdigit() else '_' + s


class Page:
    def __init__(self, drawing: Drawing, name: str, width: float, height: float):
        self.d, self.name, self.width, self.height = drawing, name, width, height
        self.shapes = []           # xml strings
        self.connects = []
        self.user = {}
        self.next_id = 1
        self.inst = {}             # instance id -> {'master': Master, 'top': MShape, 'subs': {master sid: id}, 'geom': {...}}

    def _id(self):
        i = self.next_id
        self.next_id += 1
        return i

    # ---------------------------------------------------------------------------------------- master instances
    def drop(self, master_id: int, x: float, y: float, *, part=None, text=None, props=None, name=None,
             size=None, cells=None, sub=None, label=None, glue=None, fields=None) -> int:
        """an instance of a master with its pin at (x, y) (1-D shapes: their begin/end move with it).

        size   (w, h) to resize; sub-shape sizes follow when the master's formulas are simple scalings
        text   replaces the shape's text;  label  dict(text, side='right', width, size, bold, color) = text beside it
        props  shape data values (rows the master lacks are added)
        cells  {cell: value | (value, formula)} written on the instance
        sub    {master sub-shape id: {'text', 'fields': {ix: value}, 'props', 'cells'}}
        glue   ((target shape id, target master-shape id, connection row) for begin, (...) for end) - 1-D shapes
        """
        m = self.d.masters[master_id]
        top = m.top(part)
        sid = self._id()
        w0, h0 = top.v('Width'), top.v('Height')
        w, h = (size if size else (w0, h0))
        out = {}                                        # cell -> (value, formula or None)
        angle = top.v('Angle')
        if top.is1d:
            bx, by, ex, ey = top.v('BeginX'), top.v('BeginY'), top.v('EndX'), top.v('EndY')
            if glue:
                bx, by = self.point(*glue[0])
                ex, ey = self.point(*glue[1])
            else:
                if size:                                # stretch along the line from the begin point
                    a = math.atan2(ey - by, ex - bx)
                    ex, ey = bx + w * math.cos(a), by + w * math.sin(a)
                dx, dy = x - (bx + ex) / 2, y - (by + ey) / 2
                bx, by, ex, ey = bx + dx, by + dy, ex + dx, ey + dy
            x, y = (bx + ex) / 2, (by + ey) / 2
            w = math.hypot(ex - bx, ey - by)
            angle = math.atan2(ey - by, ex - bx)
            if abs(w - w0) > 1e-9:
                hh = _lin(top.f('Height'), {}, (w, h0))
                h = hh if hh is not None else h0
            out.update({'BeginX': (bx, None), 'BeginY': (by, None), 'EndX': (ex, None), 'EndY': (ey, None),
                        'PinX': (x, 'Inh'), 'PinY': (y, 'Inh')})
            if abs(w - w0) > 1e-9 or abs(h - h0) > 1e-9:
                out['Width'] = (w, 'Inh')
                out['Height'] = (h, 'Inh')
            if abs(angle - top.v('Angle')) > 1e-9:
                out['Angle'] = (angle, 'Inh')
        else:
            out.update({'PinX': (x, None), 'PinY': (y, None)})
            if size:
                out['Width'] = (w, None)
                out['Height'] = (h, None)
        resized = abs(w - w0) > 1e-9 or abs(h - h0) > 1e-9
        if resized:
            for c in ('LocPinX', 'LocPinY'):
                val = _lin(top.f(c), {}, (w, h))
                if val is not None:
                    out[c] = (val, 'Inh')
            if top.type == 'Foreign':
                for c in ('ImgWidth', 'ImgHeight'):
                    val = _lin(top.f(c), {}, (w, h))
                    if val is not None:
                        out[c] = (val, 'Inh')
        geom = {'PinX': x, 'PinY': y, 'Width': w, 'Height': h,
                'LocPinX': out.get('LocPinX', (top.v('LocPinX'),))[0], 'LocPinY': out.get('LocPinY', (top.v('LocPinY'),))[0],
                'Angle': angle, 'FlipX': top.v('FlipX'), 'FlipY': top.v('FlipY')}
        if glue:
            for (tid, tsid, row), (cell_x, cell_y, part_no) in zip(glue, (('BeginX', 'BeginY', 9), ('EndX', 'EndY', 12))):
                tgt = self.inst[tid]['subs'].get(str(tsid), tid)
                px, py = self.point(tid, tsid, row)
                ref = 'PNT(Sheet.%d!Connections.X%d,Sheet.%d!Connections.Y%d)' % (tgt, row + 1, tgt, row + 1)
                out[cell_x] = (px, 'PNTX(LOCTOPAR(%s,Sheet.%d!EventXFMod,EventXFMod))' % (ref, tgt))
                out[cell_y] = (py, 'PNTY(LOCTOPAR(%s,Sheet.%d!EventXFMod,EventXFMod))' % (ref, tgt))
                self.connects.append("<Connect FromSheet='%d' FromCell='%s' FromPart='%d' ToSheet='%d' ToCell='Connections.X%d' ToPart='%d'/>"
                                     % (sid, cell_x, part_no, tgt, row + 1, 100 + row))
        for k, v in (cells or {}).items():
            out[k] = v if isinstance(v, tuple) else (v, None)
        xml = ["<Shape ID='%d'%s Type='%s' Master='%d'%s>" % (
            sid, (" NameU='%s' Name='%s'" % (_x(name), _x(name))) if name else '', top.type, master_id,
            (" MasterShape='%s'" % top.id) if len(m.tops) > 1 else '')]
        order = [c for c in GEOM_CELLS if c in out] + [c for c in out if c not in GEOM_CELLS]
        for c in order:
            v, f = out[c]
            xml.append(_cell(c, v, f))
        if label:
            xml.append(self._label_cells(label, w, h))
        if props:
            xml.append(self._props(props, top))
        if label:
            xml.append(self._char(label))
            xml.append('<Text>%s</Text>' % _x(label['text']))
        elif fields:
            xml.append(self._fields(top, fields))
            xml.append('<Text>%s</Text>' % (self._text_with_fields(top, text) if text is not None else self._refill(top, fields)))
        elif text is not None:
            xml.append('<Text>%s</Text>' % self._text_with_fields(top, text))
        subs = {}
        env = {top.id: (w, h)}
        if top.kids:
            xml.append('<Shapes>' + self._stubs(top.kids, env, subs, sub or {}, resized) + '</Shapes>')
        xml.append('</Shape>')
        self.shapes.append(''.join(xml))
        self.inst[sid] = {'master': m, 'top': top, 'subs': subs, 'geom': geom, 'sizes': env}
        ids = dict(subs)
        ids[top.id] = sid
        for c in m.connects:                              # the master's own glue, between this instance's parts
            a, b = ids.get(c.get('FromSheet')), ids.get(c.get('ToSheet'))
            if a and b:
                self.connects.append("<Connect FromSheet='%d' FromCell='%s' FromPart='%s' ToSheet='%d' ToCell='%s' ToPart='%s'/>" % (
                    a, _x(c.get('FromCell', '')), _x(c.get('FromPart', '')), b, _x(c.get('ToCell', '')), _x(c.get('ToPart', ''))))
        return sid

    def pin_formulas(self, tid: int, tsid, row: int, dx: float, dy: float):
        """PinX/PinY that follow a connection point on another shape (offset dx, dy): {cell: (value, formula)}"""
        tgt = self.inst[tid]['subs'].get(str(tsid), tid)
        px, py = self.point(tid, tsid, row)
        ref = 'LOCTOPAR(PNT(Sheet.%d!Connections.X%d,Sheet.%d!Connections.Y%d),Sheet.%d!EventXFMod,EventXFMod)' % (tgt, row + 1, tgt, row + 1, tgt)
        off = lambda v: ('+' if v >= 0 else '-') + _num(abs(v))
        return {'PinX': (px + dx, 'PNTX(%s)%s' % (ref, off(dx))), 'PinY': (py + dy, 'PNTY(%s)%s' % (ref, off(dy)))}

    def _stubs(self, kids, env, subs, over, resized) -> str:
        out = []
        for k in kids:
            nid = self._id()
            subs[k.id] = nid
            cells = {}
            kw, kh = k.v('Width'), k.v('Height')
            if resized:
                pw = {sid: wh for sid, wh in env.items()}
                own = (kw, kh)
                nw = _lin(k.f('Width'), pw, own)
                nh = _lin(k.f('Height'), pw, own)
                kw2 = nw if nw is not None else kw
                kh2 = nh if nh is not None else kh
                for c in ('PinX', 'PinY', 'Width', 'Height', 'LocPinX', 'LocPinY'):
                    val = _lin(k.f(c), pw, (kw2, kh2))
                    if val is not None and abs(val - k.v(c)) > 1e-9:
                        cells[c] = (val, 'Inh')
                if k.type == 'Foreign':
                    for c in ('ImgWidth', 'ImgHeight', 'ImgOffsetX', 'ImgOffsetY'):
                        val = _lin(k.f(c), pw, (kw2, kh2))
                        if val is not None and abs(val - k.v(c)) > 1e-9:
                            cells[c] = (val, 'Inh')
                env[k.id] = (kw2, kh2)
            o = over.get(k.id) or over.get(int(k.id)) or {}
            for c, v in (o.get('cells') or {}).items():
                cells[c] = v if isinstance(v, tuple) else (v, None)
            parts = ["<Shape ID='%d' Type='%s' MasterShape='%s'" % (nid, k.type, k.id)]
            inner = ''.join(_cell(c, v, f) for c, (v, f) in cells.items())
            if o.get('props'):
                inner += self._props(o['props'], k)
            if o.get('fields') is not None or o.get('text') is not None:
                inner += self._fields(k, o.get('fields') or {})
                txt = o.get('text')
                inner += '<Text>%s</Text>' % (self._text_with_fields(k, txt) if txt is not None else self._refill(k, o.get('fields') or {}))
            if k.kids:
                inner += '<Shapes>' + self._stubs(k.kids, env, subs, over, resized) + '</Shapes>'
            out.append(''.join(parts) + ('>' + inner + '</Shape>' if inner else '/>'))
        return ''.join(out)

    @staticmethod
    def _props(props, shape) -> str:
        rows = []
        labels = shape.props.get('__labels__', {}) if shape else {}
        for k, v in props.items():
            rn = k if (shape and k in shape.props) else _rowname(k)
            if shape and rn in shape.props:
                rows.append("<Row N='%s'>%s</Row>" % (rn, _cell('Value', '' if v is None else str(v), unit='STR')))
            else:
                rows.append("<Row N='%s'>%s%s%s</Row>" % (rn, _cell('Value', '' if v is None else str(v), unit='STR'),
                                                          _cell('Label', k), _cell('Type', 0)))
        return "<Section N='Property'>%s</Section>" % ''.join(rows)

    @staticmethod
    def _fields(shape, values) -> str:
        if not shape.fields:
            return ''
        rows = []
        for ix, v, unit, f in shape.fields:
            if ix in values:
                rows.append("<Row IX='%d'>%s</Row>" % (ix, _cell('Value', str(values[ix]), 'Inh' if f else None, unit or 'STR')))
        return "<Section N='Field'>%s</Section>" % ''.join(rows) if rows else ''

    @staticmethod
    def _refill(shape, values) -> str:
        """the master's text with its field results replaced (fields keep their formulas)"""
        t = shape.text or ''
        return re.sub(r"(<fld IX='(\d+)'>)(.*?)(</fld>)",
                      lambda m: m.group(1) + (_x(values[int(m.group(2))]) if int(m.group(2)) in values else m.group(3)) + m.group(4), t, flags=re.S)

    @staticmethod
    def _text_with_fields(shape, text) -> str:
        return _x(text)

    @staticmethod
    def _label_cells(label, w, h) -> str:
        side = label.get('side', 'right')
        tw = label.get('width', 1.8)
        th = label.get('height', max(h, 0.12))
        gap = label.get('gap', 0.06)
        if side == 'right':
            tx, ty = w + gap + tw / 2, h / 2
        elif side == 'left':
            tx, ty = -gap - tw / 2, h / 2
        elif side == 'below':
            tx, ty = w / 2, -gap - th / 2
        else:
            tx, ty = w / 2, h + gap + th / 2
        return ''.join([_cell('TxtPinX', tx), _cell('TxtPinY', ty), _cell('TxtWidth', tw), _cell('TxtHeight', th),
                        _cell('TxtLocPinX', tw / 2), _cell('TxtLocPinY', th / 2), _cell('TxtAngle', 0),
                        _cell('HideText', 0), _cell('VerticalAlign', 1),
                        _cell('LeftMargin', 0.01), _cell('RightMargin', 0.01), _cell('TopMargin', 0), _cell('BottomMargin', 0)])

    @staticmethod
    def _char(label) -> str:
        return ("<Section N='Character'><Row IX='0'>%s%s%s%s</Row></Section><Section N='Paragraph'><Row IX='0'>%s%s</Row></Section>" % (
            _cell('Font', label.get('font', 'Calibri')), _cell('Color', label.get('color', '#1B2330')),
            _cell('Size', label.get('size', 0.0972)), _cell('Style', 1 if label.get('bold') else 0),
            _cell('HorzAlign', {'right': 0, 'left': 2}.get(label.get('side', 'right'), 1) if 'align' not in label else label['align']),
            _cell('SpLine', -1.0)))

    # ---------------------------------------------------------------------------------------- geometry
    def point(self, inst_id: int, master_sid, row: int):
        """page coordinates of connection point `row` on a part of an instance (cached values)"""
        info = self.inst[inst_id]
        m = info['master']
        target = m.by_id[str(master_sid)]
        cx, cy = next((x, y) for ix, x, y in target.conns if ix == row)
        return self.to_page(inst_id, master_sid, cx, cy)

    def to_page(self, inst_id: int, master_sid, lx: float, ly: float):
        info = self.inst[inst_id]
        m = info['master']
        s = m.by_id[str(master_sid)]
        x, y = lx, ly
        while s is not None and s is not info['top']:
            x, y = _xf(_geom(s), x, y)
            s = s.parent
        return _xf(info['geom'], x, y)

    # ---------------------------------------------------------------------------------------- plain shapes
    def box(self, x, y, w, h, text='', fill=None, line='#4A5566', weight=0.01, size=0.1111, bold=False, color='#1B2330',
            align=1, valign=1, rounding=0.0, font='Calibri', formulas=None, props=None, dash=False, name=None, margin=0.03) -> int:
        """a rectangle (or a text block when fill and line are None) centred at (x, y)"""
        sid = self._id()
        f = formulas or {}
        geo = ("<Section N='Geometry' IX='0'>%s%s%s"
               "<Row T='MoveTo' IX='1'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='0' F='Height*0'/></Row>"
               "<Row T='LineTo' IX='2'><Cell N='X' V='%s' F='Width*1'/><Cell N='Y' V='0' F='Height*0'/></Row>"
               "<Row T='LineTo' IX='3'><Cell N='X' V='%s' F='Width*1'/><Cell N='Y' V='%s' F='Height*1'/></Row>"
               "<Row T='LineTo' IX='4'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='%s' F='Height*1'/></Row>"
               "<Row T='LineTo' IX='5'><Cell N='X' V='0' F='Geometry1.X1'/><Cell N='Y' V='0' F='Geometry1.Y1'/></Row></Section>"
               % (_cell('NoFill', 0 if fill else 1), _cell('NoLine', 0 if line else 1), _cell('NoShow', 0),
                  _num(float(w)), _num(float(w)), _num(float(h)), _num(float(h))))
        cells = [_cell('PinX', x, f.get('PinX')), _cell('PinY', y, f.get('PinY')), _cell('Width', w), _cell('Height', h),
                 _cell('LocPinX', w / 2.0, 'Width*0.5'), _cell('LocPinY', h / 2.0, 'Height*0.5'),
                 _cell('FillForegnd', fill or '#FFFFFF'), _cell('FillPattern', 1 if fill else 0),
                 _cell('LineColor', line or '#FFFFFF'), _cell('LineWeight', weight), _cell('LinePattern', (2 if dash else 1) if line else 0),
                 _cell('Rounding', rounding), _cell('VerticalAlign', valign),
                 _cell('LeftMargin', margin), _cell('RightMargin', margin), _cell('TopMargin', 0.01), _cell('BottomMargin', 0.01)]
        char = ("<Section N='Character'><Row IX='0'>%s%s%s%s</Row></Section><Section N='Paragraph'><Row IX='0'>%s%s</Row></Section>"
                % (_cell('Font', font), _cell('Color', color), _cell('Size', size), _cell('Style', 1 if bold else 0),
                   _cell('HorzAlign', align), _cell('SpLine', -1.0)))
        self.shapes.append("<Shape ID='%d'%s Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>%s%s%s%s<Text>%s</Text></Shape>" % (
            sid, (" NameU='%s' Name='%s'" % (_x(name), _x(name))) if name else '', ''.join(cells), char,
            self._props(props, None) if props else '', geo, _x(text)))
        return sid

    def text(self, x, y, w, h, text, size=0.1111, bold=False, color='#1B2330', align=0, valign=1, formulas=None):
        return self.box(x, y, w, h, text, fill=None, line=None, size=size, bold=bold, color=color, align=align, valign=valign,
                        formulas=formulas, margin=0.01)

    def line(self, x1, y1, x2, y2, color='#1B2330', weight=0.01, dash=False) -> int:
        sid = self._id()
        w = math.hypot(x2 - x1, y2 - y1)
        self.shapes.append(
            "<Shape ID='%d' Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>%s%s%s%s%s%s%s%s%s%s%s%s%s%s"
            "<Section N='Geometry' IX='0'>%s%s<Row T='MoveTo' IX='1'>%s%s</Row><Row T='LineTo' IX='2'>%s%s</Row></Section></Shape>" % (
                sid, _cell('PinX', (x1 + x2) / 2, '(BeginX+EndX)/2'), _cell('PinY', (y1 + y2) / 2, '(BeginY+EndY)/2'),
                _cell('Width', w, 'SQRT((EndX-BeginX)^2+(EndY-BeginY)^2)'), _cell('Height', 0),
                _cell('LocPinX', w / 2, 'Width*0.5'), _cell('LocPinY', 0, 'Height*0.5'),
                _cell('Angle', math.atan2(y2 - y1, x2 - x1), 'ATAN2(EndY-BeginY,EndX-BeginX)'),
                _cell('BeginX', x1), _cell('BeginY', y1), _cell('EndX', x2), _cell('EndY', y2),
                _cell('LineColor', color), _cell('LineWeight', weight), _cell('LinePattern', 2 if dash else 1),
                _cell('NoFill', 1), _cell('NoShow', 0),
                _cell('X', 0, 'Width*0'), _cell('Y', 0, 'Height*0.5'), _cell('X', w, 'Width*1'), _cell('Y', 0, 'Height*0.5')))
        return sid

    # ---------------------------------------------------------------------------------------- output
    def page_element(self, pid, rid) -> str:
        user = ''
        if self.user:
            user = "<Section N='User'>%s</Section>" % ''.join(
                "<Row N='%s'>%s%s</Row>" % (_rowname(k), _cell('Value', v, unit='BOOL' if isinstance(v, bool) else None), _cell('Prompt', ''))
                for k, v in self.user.items())
        sheet = ("<PageSheet LineStyle='0' FillStyle='0' TextStyle='0'>%s%s%s%s%s%s%s%s%s%s%s</PageSheet>" % (
            _cell('PageWidth', float(self.width)), _cell('PageHeight', float(self.height)),
            _cell('ShdwOffsetX', 0.125), _cell('ShdwOffsetY', -0.125), _cell('PageScale', 1, unit='IN_F'),
            _cell('DrawingScale', 1, unit='IN_F'), _cell('DrawingSizeType', 3), _cell('DrawingScaleType', 0),
            _cell('InhibitSnap', 0), _cell('PrintPageOrientation', 2 if self.width > self.height else 1), user))
        return "<Page ID='%d' NameU='%s' Name='%s' ViewScale='-1' ViewCenterX='%s' ViewCenterY='%s'>%s<Rel r:id='%s'/></Page>" % (
            pid, _x(self.name), _x(self.name), _num(self.width / 2.0), _num(self.height / 2.0), sheet, rid)

    def xml(self) -> str:
        return ("<?xml version='1.0' encoding='utf-8' ?>\n<PageContents xmlns='%s' xmlns:r='%s' xml:space='preserve'><Shapes>%s</Shapes>%s</PageContents>"
                % (NS, NS_R, ''.join(self.shapes), ('<Connects>%s</Connects>' % ''.join(self.connects)) if self.connects else ''))

    def rels_xml(self):
        return ''


# ------------------------------------------------------------------------------------------------------------
# filling the template's own pages: shape data, field text and port labels on the shapes already there
import xml.etree.ElementTree as ET

ET.register_namespace('', NS)
ET.register_namespace('r', NS_R)
_Q = lambda t: '{%s}%s' % (NS, t)
_REF = re.compile(r'^\s*(?:Sheet\.(\d+)!)?Prop\.(\w+)\s*$')


class TemplatePage:
    """one of the template's pages, opened for filling: find shapes by their master shape, set shape data
    (values that other shapes show through fields are updated too), set text, or remove a part."""

    def __init__(self, drawing, name, page_el, xml, rels, part=None, source=None):
        self.d, self.name, self.page_el, self.rels, self.part, self.source = drawing, name, page_el, rels, part, source
        self.root = ET.fromstring(xml)
        shapes = self.root.find(_Q('Shapes'))
        self.tops = list(shapes) if shapes is not None else []

    def instances(self):
        """[(element, Master)] for the top-level master instances on the page"""
        out = []
        for el in self.tops:
            mid = el.get('Master')
            if mid and int(mid) in self.d.masters:
                out.append((el, self.d.masters[int(mid)]))
        return out

    @staticmethod
    def stub_map(el, master) -> dict:
        """{master shape id: element} for an instance (and its sub-shapes)"""
        out = {}
        if len(master.tops) == 1:
            out[master.tops[0].id] = el

        def walk(e):
            for k in e.iter(_Q('Shape')):
                ms = k.get('MasterShape')
                if ms and k is not el:
                    out.setdefault(ms, k)
        walk(el)
        return out

    # ---- low-level edits
    @staticmethod
    def _insert(el, child):
        """put a Section / Text where Visio expects it: after cells and sections, before text and sub-shapes"""
        order = {'Cell': 0, 'Trigger': 1, 'Section': 2, 'Text': 3, 'Data1': 4, 'Data2': 5, 'Data3': 6, 'ForeignData': 7, 'Shapes': 8}
        rank = order.get(child.tag.split('}')[-1], 2)
        for i, c in enumerate(list(el)):
            if order.get(c.tag.split('}')[-1], 2) > rank:
                el.insert(i, child)
                return child
        el.append(child)
        return child

    def _section(self, el, name):
        for s in el.findall(_Q('Section')):
            if s.get('N') == name:
                return s
        s = ET.Element(_Q('Section'), {'N': name})
        return self._insert(el, s)

    def set_prop(self, el, row, value, inherited=False, label=None):
        sec = self._section(el, 'Property')
        r = next((x for x in sec.findall(_Q('Row')) if x.get('N') == row), None)
        if r is None:
            r = ET.SubElement(sec, _Q('Row'), {'N': row})
        c = next((x for x in r.findall(_Q('Cell')) if x.get('N') == 'Value'), None)
        if c is None:
            c = ET.Element(_Q('Cell'), {'N': 'Value'})
            r.insert(0, c)
        c.attrib.clear()
        c.set('N', 'Value')
        c.set('V', '' if value is None else str(value))
        c.set('U', 'STR')
        if inherited:
            c.set('F', 'Inh')
        if label and not any(x.get('N') == 'Label' for x in r.findall(_Q('Cell'))):
            ET.SubElement(r, _Q('Cell'), {'N': 'Label', 'V': label})

    def set_field(self, el, ix, value, unit='STR'):
        sec = self._section(el, 'Field')
        r = next((x for x in sec.findall(_Q('Row')) if x.get('IX') == str(ix)), None)
        if r is None:
            r = ET.SubElement(sec, _Q('Row'), {'IX': str(ix)})
        c = next((x for x in r.findall(_Q('Cell')) if x.get('N') == 'Value'), None)
        if c is None:
            c = ET.Element(_Q('Cell'), {'N': 'Value'})
            r.insert(0, c)
        c.attrib.clear()
        c.attrib.update({'N': 'Value', 'V': str(value), 'U': unit or 'STR', 'F': 'Inh'})

    def set_text(self, el, text_xml: str):
        """text_xml is Visio text markup (plain text, or with <cp/>, <pp/>, <fld> elements)"""
        old = el.find(_Q('Text'))
        if old is not None:
            el.remove(old)
        t = ET.fromstring("<Text xmlns='%s'>%s</Text>" % (NS, text_xml))
        self._insert(el, t)

    def set_cell(self, el, name, value, formula=None):
        c = next((x for x in el.findall(_Q('Cell')) if x.get('N') == name), None)
        if c is None:
            c = self._insert(el, ET.Element(_Q('Cell'), {'N': name}))
        c.attrib.clear()
        c.attrib.update({'N': name, 'V': _num(value) if isinstance(value, (int, float)) else str(value)})
        if formula:
            c.set('F', formula)

    def delete(self, el):
        """remove an inherited part of an instance, the way Visio records it: <Shape Del='1' MasterShape='n' ID='4294967295'/>"""
        ms = el.get('MasterShape')
        for c in list(el):
            el.remove(c)
        el.attrib.clear()
        el.set('Del', '1')
        if ms:
            el.set('MasterShape', ms)
        el.set('ID', '4294967295')

    # ---- filling with shape data: values flow on to the shapes and fields that show them
    def fill(self, el, master, values: dict, texts: dict | None = None, delete=(), extra_fields: dict | None = None):
        """values {(master shape id, row): value}; texts {master shape id: plain text}; delete [master shape ids]"""
        stubs = self.stub_map(el, master)
        vals = {(str(k[0]), k[1]): v for k, v in values.items()}
        fixed = set(vals)

        def ref(s, f):
            m = _REF.match(f or '')
            if m:
                return vals.get((m.group(1) or s.id, m.group(2)))
            if f and 'STRSAME(LEFT(' in f and 'trunk' in f.lower():        # NEET line text: 'Trunk' or the access VLAN text
                refs = re.findall(r'(?:Sheet\.(\d+)!)?Prop\.(\w+)', f)
                own = vals.get((s.id, '_VisDM_TYPE'), s.props.get('_VisDM_TYPE', ''))
                other = next((vals[(a or s.id, b)] for a, b in refs if (a or s.id, b) in vals and b != '_VisDM_TYPE'), None)
                if other is None and (s.id, '_VisDM_TYPE') not in vals:
                    return None
                t = own or other or ''
                return 'Trunk' if t.lower().startswith('trunk') else t
            return None
        for _ in range(6):
            changed = False
            for s in master.by_id.values():
                for row, f in s.prop_f.items():
                    if (s.id, row) in fixed:
                        continue
                    v = ref(s, f)
                    if v is not None and vals.get((s.id, row)) != v:
                        vals[(s.id, row)] = v
                        changed = True
            if not changed:
                break
        for (sid, row), v in vals.items():
            e = stubs.get(sid)
            s = master.by_id.get(sid)
            if e is None or s is None:
                continue
            self.set_prop(e, row, v, inherited=(row in s.prop_f and (sid, row) not in fixed))
        for s in master.by_id.values():
            fv = {}
            for ix, v, unit, f in s.fields:
                nv = ref(s, f)
                if nv is not None:
                    fv[ix] = nv
            fv.update((extra_fields or {}).get(s.id, {}))
            e = stubs.get(s.id)
            if fv and e is not None and s.id not in (texts or {}):
                for ix, v in fv.items():
                    unit = next((u for i, _, u, _ in s.fields if i == ix), 'STR')
                    self.set_field(e, ix, v, unit)
                if s.text is not None:
                    self.set_text(e, re.sub(r"(<fld IX='(\d+)'>)(.*?)(</fld>)",
                                            lambda m: m.group(1) + (_x(fv[int(m.group(2))]) if int(m.group(2)) in fv else m.group(3)) + m.group(4),
                                            s.text, flags=re.S))
        for sid, t in (texts or {}).items():
            e = stubs.get(str(sid))
            if e is not None:
                self.set_text(e, _x(t))
        for sid in delete:
            e = stubs.get(str(sid))
            if e is not None:
                self.delete(e)

    def _prune_connects(self):
        """glue records that point at removed shapes go too"""
        alive = set()

        def walk(el, dead):
            for k in el.findall(_Q('Shapes') + '/' + _Q('Shape')):
                d = dead or k.get('Del') == '1'
                if not d:
                    alive.add(k.get('ID'))
                walk(k, d)
        walk(self.root, False)
        con = self.root.find(_Q('Connects'))
        if con is None:
            return
        for c in list(con):
            if c.get('FromSheet') not in alive or c.get('ToSheet') not in alive:
                con.remove(c)
        if not len(con):
            self.root.remove(con)

    def xml(self) -> str:
        self._prune_connects()
        return "<?xml version='1.0' encoding='utf-8' ?>\n" + ET.tostring(self.root, encoding='unicode')


def _template_pages(d: Drawing):
    """[(name, page element xml, part, rels xml)] in page order"""
    pages = d.text('visio/pages/pages.xml')
    rels = {i: g for i, _, g in _rels(d.text('visio/pages/_rels/pages.xml.rels'))}
    out = []
    for m in re.finditer(r'<Page\b.*?</Page>', pages, re.S):
        el = m.group(0)
        nm = _attr(el.split('>', 1)[0], 'NameU') or _attr(el.split('>', 1)[0], 'Name') or ''
        rid = re.search(r"r:id=['\"](rId\d+)['\"]", el)
        if not rid or rid.group(1) not in rels:
            continue
        part = 'visio/pages/' + rels[rid.group(1)]
        rel_part = part.replace('visio/pages/', 'visio/pages/_rels/') + '.rels'
        out.append((nm, el, part, d.text(rel_part)))
    return out


def open_page(d: Drawing, name: str) -> TemplatePage:
    for nm, el, part, rels in _template_pages(d):
        if nm == name:
            tp = TemplatePage(d, nm, el, d.parts[part], rels, part=part)
            d.tpages.append(tp)
            return tp
    raise KeyError('The template has no page named %r' % name)


def copy_page(d: Drawing, name: str, new_name: str) -> TemplatePage:
    for nm, el, part, rels in _template_pages(d):
        if nm == name:
            tp = TemplatePage(d, d._page_name(new_name), el, d.parts[part], rels, part=None, source=name)
            d.tpages.append(tp)
            return tp
    raise KeyError('The template has no page named %r' % name)


def instance_page(d: Drawing, master_id: int, new_name: str, like_page: str) -> TemplatePage:
    """a new page with one instance of a page-sized master, set up like one of the template's pages, ready to fill"""
    src = next((t for t in _template_pages(d) if t[0] == like_page), None)
    if src is None:
        raise KeyError('The template has no page named %r' % like_page)
    el = src[1]
    m = d.masters[master_id]
    w, h = m.size()
    pw = float(re.search(r"<Cell N='PageWidth' V='([^']*)'", el).group(1)) if "N='PageWidth'" in el else w + 1
    ph = float(re.search(r"<Cell N='PageHeight' V='([^']*)'", el).group(1)) if "N='PageHeight'" in el else h + 1
    pw, ph = max(pw, w + 0.5), max(ph, h + 0.5)
    el = re.sub(r"(<Cell N='PageWidth' V=')[^']*'", lambda x: x.group(1) + _num(pw) + "'", el)
    el = re.sub(r"(<Cell N='PageHeight' V=')[^']*'", lambda x: x.group(1) + _num(ph) + "'", el)
    pg = Page(d, new_name, pw, ph)
    pg.drop(master_id, pw / 2.0, ph / 2.0)
    tp = TemplatePage(d, d._page_name(new_name), el, pg.xml(), '', part=None, source=None)
    d.tpages.append(tp)
    return tp


def remove_page(d: Drawing, name: str) -> None:
    pages = d.text('visio/pages/pages.xml')
    for nm, el, part, rels in _template_pages(d):
        if nm == name:
            rid = re.search(r"r:id=['\"](rId\d+)['\"]", el).group(1)
            d.put('visio/pages/pages.xml', pages.replace(el, ''))
            d.put('visio/pages/_rels/pages.xml.rels', _rels_xml([r for r in _rels(d.text('visio/pages/_rels/pages.xml.rels')) if r[0] != rid]))
            d.parts.pop(part, None)
            d.parts.pop(part.replace('visio/pages/', 'visio/pages/_rels/') + '.rels', None)
            ct = d.text('[Content_Types].xml')
            d.put('[Content_Types].xml', re.sub(r"<Override PartName=['\"]/%s['\"][^>]*/>" % re.escape(part), '', ct))
            d.tpages = [t for t in d.tpages if t.name != name]
            return


def write_template_pages(d: Drawing) -> None:
    """put opened / copied template pages back into the package (copies go after their source page)"""
    last_after = {}
    for tp in d.tpages:
        if tp.part:
            d.put(tp.part, tp.xml())
            continue
        pages = d.text('visio/pages/pages.xml')
        prels = _rels(d.text('visio/pages/_rels/pages.xml.rels'))
        part = d._unique('visio/pages', 'page', 'xml')
        d.put(part, tp.xml())
        if tp.rels:
            d.put(part.replace('visio/pages/', 'visio/pages/_rels/') + '.rels', tp.rels)
        d._content_type(part=part, ct=CT_PAGE)
        rid = 'rId%d' % (max([int(i[3:]) for i, _, _ in prels if i[3:].isdigit()] or [0]) + 1)
        prels.append((rid, REL_PAGE, part.split('visio/pages/', 1)[1]))
        d.put('visio/pages/_rels/pages.xml.rels', _rels_xml(prels))
        pid = max([int(i) for i in re.findall(r"<Page\b[^>]*\bID=['\"](\d+)['\"]", pages)] or [0]) + 1
        head, rest = tp.page_el.split('>', 1)
        head = re.sub(r"\bID=['\"]\d+['\"]", "ID='%d'" % pid, head, count=1)
        head = re.sub(r"\bNameU=['\"][^'\"]*['\"]", "NameU='%s'" % _x(tp.name), head, count=1)
        head = re.sub(r"\bName=['\"][^'\"]*['\"]", "Name='%s'" % _x(tp.name), head, count=1)
        rest = re.sub(r"r:id=['\"]rId\d+['\"]", "r:id='%s'" % rid, rest)
        el = head + '>' + rest
        anchor = last_after.get(tp.source)
        if anchor is None:
            src = next((e for nm, e, _, _ in _template_pages(d) if nm == tp.source), None)
            anchor = src
        if anchor and anchor in pages:
            pages = pages.replace(anchor, anchor + el, 1)
        else:
            pages = pages.replace('</Pages>', el + '</Pages>')
        last_after[tp.source] = el
        d.put('visio/pages/pages.xml', pages)
        tp.part = part
