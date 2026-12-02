"""Write a Visio (.vsdx) topology diagram of the captured devices and the links between them.

A .vsdx is a zip of XML parts. This writes them directly (no Visio, no extra library):
one page, one shape per captured device (with shape data), one glued connector per device pair.

Layout: each connected group is drawn as a tree from its STP root (the device that is root for the most VLANs).
Switches whose downstream switches have nothing below them get those stacked in a column underneath,
so a site of a hundred switches stays a readable width. Links that are not part of the tree (the
redundant ones) are drawn too. Connectors are glued, so moving a device in Visio drags its links with it.
"""
from __future__ import annotations

import collections
import datetime as dt
import math
import zipfile
from xml.sax.saxutils import escape

NS = 'http://schemas.microsoft.com/office/visio/2012/main'
NS_R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
REL_DOC = 'http://schemas.microsoft.com/visio/2010/relationships/document'
REL_PAGES = 'http://schemas.microsoft.com/visio/2010/relationships/pages'
REL_PAGE = 'http://schemas.microsoft.com/visio/2010/relationships/page'
REL_WINDOWS = 'http://schemas.microsoft.com/visio/2010/relationships/windows'

# sizes in inches
BOX_W, BOX_H = 1.9, 0.72
SLOT_W = 2.35          # horizontal space per column
ROW_H = 1.55           # vertical space per tree level
STACK_H = 0.95         # vertical step inside a stacked column
STACK_MAX = 8          # stacked switches per column before starting another column
STACK_MIN = 2          # stack leaf switches under a parent once it has this many
ASPECT = 1.6           # aim for a page about this much wider than tall
MARGIN = 0.8

FILL = {               # by platform family
    'NX-OS': '#1F4FA8', 'IOS-XE': '#2E7D5B', 'IOS': '#6A4C93', 'Stratix': '#B0531C', '': '#5D6878'}
LINE = '#4A5566'
LINE_BAD = '#C62828'


def _family(platform: str, model: str) -> str:
    if (model or '').startswith('1783'):
        return 'Stratix'
    return platform if platform in FILL else ''


def _x(v) -> str:
    return escape(str(v if v is not None else ''), {'"': '&quot;'})


def _num(v: float) -> str:
    return ('%.4f' % v).rstrip('0').rstrip('.')


class _Layout:
    def __init__(self, names, adj, score):
        self.adj, self.score = adj, score
        self.pos: dict[str, tuple[float, float]] = {}     # hostname -> (column x, row y) in slot units, y grows down
        self.names = names

    def run(self):
        placed, x0, singles = set(), 0.0, []
        comps = self._components()
        comps.sort(key=len, reverse=True)
        for comp in comps:
            if len(comp) == 1:
                singles.append(next(iter(comp)))
                continue
            root = max(comp, key=lambda h: (self.score[h], len(self.adj[h]), h))
            kids = self._tree(root)
            w = self._pack(root, kids, x0)
            x0 += w + 0.6
            placed |= comp
        bottom = max((y for _, y in self.pos.values()), default=-1) + 1.4
        per_row = max(6, int(x0) or 6)
        for i, h in enumerate(sorted(singles)):
            self.pos[h] = (i % per_row, bottom + (i // per_row) * STACK_H / ROW_H)
        return singles

    def _height(self, n, kids):
        k = kids.get(n, [])
        if not k:
            return 1.0
        leaves = [c for c in k if not kids.get(c)]
        stacked = leaves if len(leaves) >= STACK_MIN else []
        h = 0.0
        if stacked:
            h = (min(len(stacked), STACK_MAX) - 1) * STACK_H / ROW_H + 1
        for c in k:
            if c not in stacked:
                h = max(h, self._height(c, kids))
        return 1 + h

    def _pack(self, root, kids, x0):
        """Root on top; its branches packed into shelves so the drawing is roughly ASPECT wide, not one long row."""
        branches = kids.get(root, [])
        if len(branches) <= 3:
            return self._place(root, kids, x0, 0.0)
        size = {c: (self._width(c, kids), self._height(c, kids)) for c in branches}
        area = sum(w * h * ROW_H * SLOT_W for w, h in size.values())
        target = max(max(w for w, _ in size.values()), math.sqrt(area * ASPECT) / SLOT_W)
        # tall branches first so each shelf is even; keep big ones together
        order = sorted(branches, key=lambda c: (-size[c][1], -size[c][0], c))
        shelves, cur, cur_w = [], [], 0.0
        for c in order:
            w = size[c][0]
            if cur and cur_w + w > target:
                shelves.append(cur)
                cur, cur_w = [], 0.0
            cur.append(c)
            cur_w += w
        if cur:
            shelves.append(cur)
        width = max(sum(size[c][0] for c in sh) for sh in shelves)
        self.pos[root] = (x0 + width / 2 - 0.5, 0.0)
        y = 1.0
        for sh in shelves:
            sw = sum(size[c][0] for c in sh)
            x = x0 + (width - sw) / 2
            for c in sh:
                self._place(c, kids, x, y)
                x += size[c][0]
            y += max(size[c][1] for c in sh) + 0.45
        return width

    def _components(self):
        seen, out = set(), []
        for h in self.names:
            if h in seen:
                continue
            c, st = set(), [h]
            while st:
                x = st.pop()
                if x not in c:
                    c.add(x)
                    st.extend(self.adj[x])
            seen |= c
            out.append(c)
        return out

    def _tree(self, root):
        kids = collections.defaultdict(list)
        seen, q = {root}, [root]
        for x in q:     # breadth first, strongest neighbours first so the tree follows the core
            for y in sorted(self.adj[x], key=lambda h: (-self.score[h], -len(self.adj[h]), h)):
                if y not in seen:
                    seen.add(y)
                    kids[x].append(y)
                    q.append(y)
        return kids

    def _width(self, n, kids):
        k = kids.get(n, [])
        if not k:
            return 1.0
        leaves = [c for c in k if not kids.get(c)]
        inner = [c for c in k if kids.get(c)]
        stacked = leaves if len(leaves) >= STACK_MIN else []
        inner_w = sum(self._width(c, kids) for c in inner + [c for c in leaves if c not in stacked])
        cols = math.ceil(len(stacked) / STACK_MAX) if stacked else 0
        return max(1.0, inner_w + cols)

    def _place(self, n, kids, x, y):
        w = self._width(n, kids)
        self.pos[n] = (x + w / 2 - 0.5, y)
        k = kids.get(n, [])
        leaves = [c for c in k if not kids.get(c)]
        stacked = leaves if len(leaves) >= STACK_MIN else []
        side = [c for c in k if c not in stacked]
        cx = x
        if stacked:     # columns of leaf switches on the left of this subtree
            for i, c in enumerate(sorted(stacked)):
                self.pos[c] = (cx + i // STACK_MAX, y + 1 + (i % STACK_MAX) * STACK_H / ROW_H)
            cx += math.ceil(len(stacked) / STACK_MAX)
        for c in side:
            cx += self._place(c, kids, cx, y + 1)
        return w


def build_topology(T: dict) -> dict:
    """Pull devices and links out of the site book tables."""
    dev_t = T['Devices']
    col = {c: i for i, c in enumerate(dev_t.columns)}
    devices = {}
    for r in dev_t.rows:
        devices[r[col['Hostname']]] = {c: r[i] for c, i in col.items()}

    lk = T['Links']
    lc = {c: i for i, c in enumerate(lk.columns)}
    pairs = collections.OrderedDict()
    for r in lk.rows:
        a, b = r[lc['Device A']], r[lc['Device B']]
        if a not in devices or b not in devices or a == b:
            continue
        key = tuple(sorted((a, b)))
        flip = key[0] != a
        pa, pb = r[lc['Port A']], r[lc['Port B']]
        poa, pob = r[lc['Po A']], r[lc['Po B']]
        if flip:
            pa, pb, poa, pob = pb, pa, pob, poa
        p = pairs.setdefault(key, {'ports': [], 'pos': set(), 'issues': set()})
        p['ports'].append((pa or '', pb or ''))
        if poa or pob:
            p['pos'].add('%s / %s' % (poa or '-', pob or '-'))
        if r[lc['Issues']]:
            p['issues'].update(x.strip() for x in str(r[lc['Issues']]).split(';') if x.strip())

    adj = collections.defaultdict(set)
    for a, b in pairs:
        adj[a].add(b)
        adj[b].add(a)
    score = collections.Counter()
    if 'STP roots' in T:
        sc = {c: i for i, c in enumerate(T['STP roots'].columns)}
        for r in T['STP roots'].rows:
            if str(r[sc['Is root']]).lower() == 'yes':
                score[r[sc['Hostname']]] += 1
    return {'devices': devices, 'pairs': pairs, 'adj': adj, 'score': score}


def _box(sid, name, d, x, y):
    fam = _family(d.get('Platform') or '', d.get('Model') or '')
    fill = FILL[fam]
    model = d.get('Model') or ''
    stack = d.get('Stack members')
    if stack and str(stack) not in ('', '1'):
        model += ' x%s' % stack
    ip = d.get('Mgmt IP') or ''
    props = [('Hostname', name), ('Model', d.get('Model')), ('Platform', d.get('Platform')), ('Version', d.get('Version')),
             ('Serial', d.get('Serial(s)')), ('MgmtIP', ip), ('SNMPLocation', d.get('SNMP location')),
             ('Ports', d.get('Ports')), ('Connected', d.get('Connected'))]
    prop_xml = ''.join(
        "<Row N='%s'><Cell N='Value' V='%s' U='STR'/><Cell N='Prompt' V=''/><Cell N='Label' V='%s'/>"
        "<Cell N='Type' V='0'/><Cell N='SortKey' V='%d'/></Row>" % (k, _x(v), _x(k.replace('MgmtIP', 'Mgmt IP').replace('SNMPLocation', 'SNMP location')), i)
        for i, (k, v) in enumerate(props))
    text = "<cp IX='0'/>%s\n<cp IX='1'/>%s%s" % (_x(name), _x(model), ('\n' + _x(ip)) if ip else '')
    return f"""<Shape ID='{sid}' NameU='{_x(name)}' Name='{_x(name)}' Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>
<Cell N='PinX' V='{_num(x)}'/><Cell N='PinY' V='{_num(y)}'/><Cell N='Width' V='{BOX_W}'/><Cell N='Height' V='{BOX_H}'/>
<Cell N='LocPinX' V='{BOX_W / 2}' F='Width*0.5'/><Cell N='LocPinY' V='{BOX_H / 2}' F='Height*0.5'/><Cell N='Angle' V='0'/>
<Cell N='FillForegnd' V='{fill}'/><Cell N='FillPattern' V='1'/><Cell N='LineColor' V='{fill}'/><Cell N='LineWeight' V='0.01'/>
<Cell N='Rounding' V='0.08'/><Cell N='VerticalAlign' V='1'/>
<Cell N='LeftMargin' V='0.04'/><Cell N='RightMargin' V='0.04'/><Cell N='TopMargin' V='0.03'/><Cell N='BottomMargin' V='0.03'/>
<Section N='Character'><Row IX='0'><Cell N='Font' V='Calibri'/><Cell N='Color' V='#FFFFFF'/><Cell N='Size' V='0.1111'/><Cell N='Style' V='1'/></Row>
<Row IX='1'><Cell N='Font' V='Calibri'/><Cell N='Color' V='#FFFFFF'/><Cell N='Size' V='0.0972'/><Cell N='Style' V='0'/></Row></Section>
<Section N='Paragraph'><Row IX='0'><Cell N='HorzAlign' V='1'/></Row></Section>
<Section N='Property'>{prop_xml}</Section>
<Section N='Geometry' IX='0'><Cell N='NoFill' V='0'/><Cell N='NoLine' V='0'/><Cell N='NoShow' V='0'/>
<Row T='MoveTo' IX='1'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='0' F='Height*0'/></Row>
<Row T='LineTo' IX='2'><Cell N='X' V='{BOX_W}' F='Width*1'/><Cell N='Y' V='0' F='Height*0'/></Row>
<Row T='LineTo' IX='3'><Cell N='X' V='{BOX_W}' F='Width*1'/><Cell N='Y' V='{BOX_H}' F='Height*1'/></Row>
<Row T='LineTo' IX='4'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='{BOX_H}' F='Height*1'/></Row>
<Row T='LineTo' IX='5'><Cell N='X' V='0' F='Geometry1.X1'/><Cell N='Y' V='0' F='Geometry1.Y1'/></Row></Section>
<Text>{text}</Text></Shape>"""


def _connector(sid, a_id, b_id, a, b, info):
    (bx, by), (ex, ey) = a, b
    dx, dy = ex - bx, ey - by
    length = math.hypot(dx, dy) or 0.01
    angle = math.atan2(dy, dx)
    n = len(info['ports'])
    bad = bool(info['issues'])
    color = LINE_BAD if bad else LINE
    weight = 0.03 if n > 1 or info['pos'] else 0.0139
    if n == 1:
        label = '%s - %s' % info['ports'][0]
    else:
        label = '%d links' % n + ((' (Po %s)' % ', '.join(sorted(info['pos']))) if info['pos'] else '')
    if bad:
        label += '\n' + '; '.join(sorted(info['issues']))
    ports = '; '.join('%s - %s' % p for p in info['ports'])
    props = [('Ports', ports), ('PortChannels', ', '.join(sorted(info['pos']))), ('Issues', '; '.join(sorted(info['issues'])))]
    prop_xml = ''.join("<Row N='%s'><Cell N='Value' V='%s' U='STR'/><Cell N='Label' V='%s'/><Cell N='Type' V='0'/></Row>"
                       % (k, _x(v), _x(k.replace('PortChannels', 'Port-channels'))) for k, v in props)
    return f"""<Shape ID='{sid}' NameU='Link.{sid}' Name='Link.{sid}' Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>
<Cell N='PinX' V='{_num((bx + ex) / 2)}' F='(BeginX+EndX)/2'/><Cell N='PinY' V='{_num((by + ey) / 2)}' F='(BeginY+EndY)/2'/>
<Cell N='Width' V='{_num(length)}' F='SQRT((EndX-BeginX)^2+(EndY-BeginY)^2)'/><Cell N='Height' V='0'/>
<Cell N='LocPinX' V='{_num(length / 2)}' F='Width*0.5'/><Cell N='LocPinY' V='0' F='Height*0.5'/>
<Cell N='Angle' V='{_num(angle)}' F='ATAN2(EndY-BeginY,EndX-BeginX)'/>
<Cell N='BeginX' V='{_num(bx)}' F='_WALKGLUE(BegTrigger,EndTrigger,WalkPreference)'/>
<Cell N='BeginY' V='{_num(by)}' F='_WALKGLUE(BegTrigger,EndTrigger,WalkPreference)'/>
<Cell N='EndX' V='{_num(ex)}' F='_WALKGLUE(EndTrigger,BegTrigger,WalkPreference)'/>
<Cell N='EndY' V='{_num(ey)}' F='_WALKGLUE(EndTrigger,BegTrigger,WalkPreference)'/>
<Cell N='BegTrigger' V='2' F='_XFTRIGGER(Sheet.{a_id}!EventXFMod)'/><Cell N='EndTrigger' V='2' F='_XFTRIGGER(Sheet.{b_id}!EventXFMod)'/>
<Cell N='WalkPreference' V='0'/><Cell N='ObjType' V='2'/><Cell N='ShapePlowCode' V='0'/>
<Cell N='LineColor' V='{color}'/><Cell N='LineWeight' V='{weight}'/><Cell N='LinePattern' V='1'/><Cell N='NoFill' V='1'/>
<Cell N='TxtPinX' V='{_num(length / 2)}' F='Width*0.5'/><Cell N='TxtPinY' V='0'/><Cell N='TxtWidth' V='1.6'/><Cell N='TxtHeight' V='0.3'/>
<Cell N='TxtLocPinX' V='0.8' F='TxtWidth*0.5'/><Cell N='TxtLocPinY' V='0.15' F='TxtHeight*0.5'/>
<Cell N='TxtAngle' V='{_num(-angle)}' F='-Angle'/>
<Cell N='TextBkgnd' V='#FFFFFF' F='THEMEGUARD(RGB(255,255,255))'/><Cell N='TextBkgndTrans' V='0.1'/>
<Section N='Character'><Row IX='0'><Cell N='Font' V='Calibri'/><Cell N='Color' V='{color}'/><Cell N='Size' V='0.0833'/></Row></Section>
<Section N='Property'>{prop_xml}</Section>
<Section N='Geometry' IX='0'><Cell N='NoFill' V='1'/><Cell N='NoLine' V='0'/><Cell N='NoShow' V='0'/>
<Row T='MoveTo' IX='1'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='0' F='Height*0'/></Row>
<Row T='LineTo' IX='2'><Cell N='X' V='{_num(length)}' F='Width*1'/><Cell N='Y' V='0' F='Height*0'/></Row></Section>
<Text>{_x(label)}</Text></Shape>"""


def _note(sid, x, y, w, h, text, size=0.1667, bold=1, color='#1B2330', align=0):
    return f"""<Shape ID='{sid}' NameU='Text.{sid}' Name='Text.{sid}' Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>
<Cell N='PinX' V='{_num(x)}'/><Cell N='PinY' V='{_num(y)}'/><Cell N='Width' V='{_num(w)}'/><Cell N='Height' V='{_num(h)}'/>
<Cell N='LocPinX' V='{_num(w / 2)}' F='Width*0.5'/><Cell N='LocPinY' V='{_num(h / 2)}' F='Height*0.5'/>
<Cell N='LinePattern' V='0'/><Cell N='FillPattern' V='0'/><Cell N='VerticalAlign' V='0'/>
<Section N='Character'><Row IX='0'><Cell N='Font' V='Calibri'/><Cell N='Color' V='{color}'/><Cell N='Size' V='{size}'/><Cell N='Style' V='{bold}'/></Row></Section>
<Section N='Paragraph'><Row IX='0'><Cell N='HorzAlign' V='{align}'/></Row></Section>
<Text>{_x(text)}</Text></Shape>"""


def _legend(sid, x, y):
    out, i = [], 0
    for fam, label in (('NX-OS', 'NX-OS (Nexus)'), ('IOS-XE', 'IOS-XE (Catalyst)'), ('IOS', 'IOS'), ('Stratix', 'Rockwell Stratix')):
        yy = y - i * 0.3
        out.append(f"""<Shape ID='{sid}' NameU='Legend.{sid}' Name='Legend.{sid}' Type='Shape' LineStyle='0' FillStyle='0' TextStyle='0'>
<Cell N='PinX' V='{_num(x + 0.15)}'/><Cell N='PinY' V='{_num(yy)}'/><Cell N='Width' V='0.3'/><Cell N='Height' V='0.18'/>
<Cell N='LocPinX' V='0.15' F='Width*0.5'/><Cell N='LocPinY' V='0.09' F='Height*0.5'/>
<Cell N='FillForegnd' V='{FILL[fam]}'/><Cell N='FillPattern' V='1'/><Cell N='LineColor' V='{FILL[fam]}'/><Cell N='Rounding' V='0.03'/>
<Section N='Geometry' IX='0'><Cell N='NoFill' V='0'/><Cell N='NoLine' V='0'/><Cell N='NoShow' V='0'/>
<Row T='MoveTo' IX='1'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='0' F='Height*0'/></Row>
<Row T='LineTo' IX='2'><Cell N='X' V='0.3' F='Width*1'/><Cell N='Y' V='0' F='Height*0'/></Row>
<Row T='LineTo' IX='3'><Cell N='X' V='0.3' F='Width*1'/><Cell N='Y' V='0.18' F='Height*1'/></Row>
<Row T='LineTo' IX='4'><Cell N='X' V='0' F='Width*0'/><Cell N='Y' V='0.18' F='Height*1'/></Row>
<Row T='LineTo' IX='5'><Cell N='X' V='0' F='Geometry1.X1'/><Cell N='Y' V='0' F='Geometry1.Y1'/></Row></Section></Shape>""")
        sid += 1
        out.append(_note(sid, x + 1.45, yy, 2.0, 0.25, label, size=0.1111, bold=0))
        sid += 1
        i += 1
    out.append(_note(sid, x + 1.6, y - i * 0.3 - 0.15, 3.4, 0.5, 'Line labels: upper device port - lower device port. Thick: several links or a port-channel. Red: native VLAN or access/trunk mismatch',
                     size=0.0972, bold=0, color=LINE_BAD))
    return out, sid + 1


def write_vsdx(T: dict, path: str, site: str = '', captured: str = '') -> dict:
    """Write the diagram. Returns counts for the caller."""
    topo = build_topology(T)
    devices, pairs, adj, score = topo['devices'], topo['pairs'], topo['adj'], topo['score']
    lay = _Layout(list(devices), adj, score)
    singles = lay.run()

    max_col = max((x for x, _ in lay.pos.values()), default=0) + 1
    max_row = max((y for _, y in lay.pos.values()), default=0) + 1
    page_w = max(17.0, max_col * SLOT_W + 2 * MARGIN)
    page_h = max(11.0, max_row * ROW_H + 2 * MARGIN + 1.6)
    top = page_h - MARGIN - 1.4

    def at(h):
        cx, cy = lay.pos[h]
        return MARGIN + cx * SLOT_W + SLOT_W / 2, top - cy * ROW_H - BOX_H / 2

    shapes, connects, ids, sid = [], [], {}, 1
    title = '%s network topology' % (site or 'Site')
    sub = 'From the device captures%s. %d devices, %d device pairs linked (CDP/LLDP). Generated %s by Site Book.' % (
        (' of ' + captured) if captured else '', len(devices), len(pairs), dt.date.today().isoformat())
    shapes.append(_note(sid, MARGIN + 4.5, page_h - MARGIN - 0.2, 9, 0.4, title, size=0.2778)); sid += 1
    shapes.append(_note(sid, MARGIN + 4.5, page_h - MARGIN - 0.6, 9, 0.3, sub, size=0.1111, bold=0, color='#5D6878')); sid += 1
    leg, sid = _legend(sid, page_w - MARGIN - 3.8, page_h - MARGIN - 0.15)
    shapes.extend(leg)
    if singles:
        ys = min(at(h)[1] for h in singles) + BOX_H / 2 + 0.35
        shapes.append(_note(sid, MARGIN + 3.5, ys, 7, 0.3, 'Captured devices with no link to another captured device',
                            size=0.1111, bold=1, color='#5D6878'))
        sid += 1
    # connectors go first so they sit behind the boxes
    conn_xml = []
    conn_ids = {}
    for key in pairs:
        conn_ids[key] = sid
        sid += 1
    for h in devices:
        ids[h] = sid
        sid += 1
    for (a, b), info in pairs.items():
        cid = conn_ids[(a, b)]
        # begin at the upper device (left if level) so each label reads upper port - lower port
        pa, pb = at(a), at(b)
        if (pb[1], -pb[0]) > (pa[1], -pa[0]):
            a, b = b, a
            info = dict(info, ports=[(y, x) for x, y in info['ports']],
                        pos={' / '.join(reversed(p.split(' / '))) for p in info['pos']})
        conn_xml.append(_connector(cid, ids[a], ids[b], at(a), at(b), info))
        connects.append(f"<Connect FromSheet='{cid}' FromCell='BeginX' FromPart='9' ToSheet='{ids[a]}' ToCell='PinX' ToPart='3'/>")
        connects.append(f"<Connect FromSheet='{cid}' FromCell='EndX' FromPart='12' ToSheet='{ids[b]}' ToCell='PinX' ToPart='3'/>")
    box_xml = [_box(ids[h], h, d, *at(h)) for h, d in devices.items()]
    page = (f"<?xml version='1.0' encoding='utf-8' ?>\n<PageContents xmlns='{NS}' xmlns:r='{NS_R}' xml:space='preserve'>"
            "<Shapes>" + ''.join(shapes + conn_xml + box_xml) + "</Shapes>"
            "<Connects>" + ''.join(connects) + "</Connects></PageContents>")

    pages = (f"<?xml version='1.0' encoding='utf-8' ?>\n<Pages xmlns='{NS}' xmlns:r='{NS_R}' xml:space='preserve'>"
             f"<Page ID='0' NameU='Topology' Name='Topology' ViewScale='-1' ViewCenterX='{_num(page_w / 2)}' ViewCenterY='{_num(page_h / 2)}'>"
             f"<PageSheet LineStyle='0' FillStyle='0' TextStyle='0'><Cell N='PageWidth' V='{_num(page_w)}'/><Cell N='PageHeight' V='{_num(page_h)}'/>"
             "<Cell N='ShdwOffsetX' V='0.125'/><Cell N='ShdwOffsetY' V='-0.125'/><Cell N='PageScale' V='1' U='IN_F'/><Cell N='DrawingScale' V='1' U='IN_F'/>"
             "<Cell N='DrawingSizeType' V='3'/><Cell N='DrawingScaleType' V='0'/><Cell N='InhibitSnap' V='0'/><Cell N='UIVisibility' V='0'/>"
             "<Cell N='PrintPageOrientation' V='2'/></PageSheet><Rel r:id='rId1'/></Page></Pages>")

    document = (f"<?xml version='1.0' encoding='utf-8' ?>\n<VisioDocument xmlns='{NS}' xmlns:r='{NS_R}' xml:space='preserve'>"
                "<DocumentSettings TopPage='0' DefaultTextStyle='0' DefaultLineStyle='0' DefaultFillStyle='0' DefaultGuideStyle='0'>"
                "<GlueSettings>9</GlueSettings><SnapSettings>65847</SnapSettings><SnapExtensions>34</SnapExtensions>"
                "<DynamicGridEnabled>1</DynamicGridEnabled><ProtectStyles>0</ProtectStyles><ProtectShapes>0</ProtectShapes>"
                "<ProtectMasters>0</ProtectMasters><ProtectBkgnds>0</ProtectBkgnds></DocumentSettings>"
                "<Colors><ColorEntry IX='0' RGB='#000000'/><ColorEntry IX='1' RGB='#FFFFFF'/></Colors>"
                "<FaceNames><FaceName NameU='Calibri' UnicodeRanges='-536859905 -1073732485 9 0' CharSets='536871423 0' Panose='2 15 5 2 2 2 4 3 2 4' Flags='325'/></FaceNames>"
                "<StyleSheets><StyleSheet ID='0' NameU='No Style' Name='No Style'>"
                "<Cell N='EnableLineProps' V='1'/><Cell N='EnableFillProps' V='1'/><Cell N='EnableTextProps' V='1'/><Cell N='HideForApply' V='0'/>"
                "<Cell N='LineWeight' V='0.01041666666666667'/><Cell N='LineColor' V='0'/><Cell N='LinePattern' V='1'/><Cell N='Rounding' V='0'/>"
                "<Cell N='EndArrowSize' V='2'/><Cell N='BeginArrow' V='0'/><Cell N='EndArrow' V='0'/><Cell N='LineCap' V='0'/><Cell N='BeginArrowSize' V='2'/>"
                "<Cell N='LineColorTrans' V='0'/><Cell N='CompoundType' V='0'/><Cell N='FillForegnd' V='1'/><Cell N='FillBkgnd' V='0'/>"
                "<Cell N='FillPattern' V='1'/><Cell N='ShdwForegnd' V='0'/><Cell N='ShdwPattern' V='0'/><Cell N='FillForegndTrans' V='0'/>"
                "<Cell N='FillBkgndTrans' V='0'/><Cell N='ShdwForegndTrans' V='0'/><Cell N='ShapeShdwType' V='0'/><Cell N='ShapeShdwOffsetX' V='0'/>"
                "<Cell N='ShapeShdwOffsetY' V='0'/><Cell N='ShapeShdwObliqueAngle' V='0'/><Cell N='ShapeShdwScaleFactor' V='1'/><Cell N='ShapeShdwBlur' V='0'/>"
                "<Cell N='ShapeShdwShow' V='0'/><Cell N='LeftMargin' V='0'/><Cell N='RightMargin' V='0'/><Cell N='TopMargin' V='0'/><Cell N='BottomMargin' V='0'/>"
                "<Cell N='VerticalAlign' V='1'/><Cell N='TextBkgnd' V='0'/><Cell N='DefaultTabStop' V='0.5'/><Cell N='TextDirection' V='0'/>"
                "<Cell N='TextBkgndTrans' V='0'/><Cell N='LockTextEdit' V='0'/><Cell N='LockVtxEdit' V='0'/><Cell N='NoAlignBox' V='0'/>"
                "<Cell N='NoLiveDynamics' V='0'/><Cell N='QuickStyleLineColor' V='100'/><Cell N='QuickStyleFillColor' V='100'/>"
                "<Section N='Character'><Row IX='0'><Cell N='Font' V='Calibri'/><Cell N='Color' V='0'/><Cell N='Style' V='0'/><Cell N='Case' V='0'/>"
                "<Cell N='Pos' V='0'/><Cell N='FontScale' V='1'/><Cell N='Size' V='0.1666666666666667'/><Cell N='DblUnderline' V='0'/>"
                "<Cell N='Overline' V='0'/><Cell N='Strikethru' V='0'/><Cell N='DoubleStrikethrough' V='0'/><Cell N='Letterspace' V='0'/>"
                "<Cell N='ColorTrans' V='0'/><Cell N='AsianFont' V='0'/><Cell N='ComplexScriptFont' V='0'/><Cell N='ComplexScriptSize' V='-1'/>"
                "<Cell N='LangID' V='en-GB'/></Row></Section>"
                "<Section N='Paragraph'><Row IX='0'><Cell N='IndFirst' V='0'/><Cell N='IndLeft' V='0'/><Cell N='IndRight' V='0'/>"
                "<Cell N='SpLine' V='-1.2'/><Cell N='SpBefore' V='0'/><Cell N='SpAfter' V='0'/><Cell N='HorzAlign' V='1'/><Cell N='Bullet' V='0'/>"
                "<Cell N='BulletStr' V=''/><Cell N='BulletFont' V='0'/><Cell N='BulletFontSize' V='-1'/><Cell N='TextPosAfterBullet' V='0'/>"
                "<Cell N='Flags' V='0'/></Row></Section></StyleSheet></StyleSheets>"
                "<DocumentSheet NameU='TheDoc' Name='TheDoc' LineStyle='0' FillStyle='0' TextStyle='0'>"
                "<Cell N='OutputFormat' V='0'/><Cell N='LockPreview' V='0'/><Cell N='AddMarkup' V='0'/><Cell N='ViewMarkup' V='0'/>"
                "<Cell N='DocLockReplace' V='0'/><Cell N='NoCoauth' V='0'/><Cell N='DocLockDuplicatePage' V='0'/><Cell N='PreviewQuality' V='0'/>"
                "<Cell N='PreviewScope' V='0'/><Cell N='DocLangID' V='en-GB'/></DocumentSheet></VisioDocument>")

    windows = (f"<?xml version='1.0' encoding='utf-8' ?>\n<Windows ClientWidth='1600' ClientHeight='900' xmlns='{NS}' xmlns:r='{NS_R}' xml:space='preserve'>"
               "<Window ID='0' WindowType='Drawing' WindowState='1073741824' WindowLeft='-8' WindowTop='-31' WindowWidth='1616' WindowHeight='939' "
               "ContainerType='Page' Page='0' ViewScale='-1' ViewCenterX='%s' ViewCenterY='%s'><ShowRulers>1</ShowRulers><ShowGrid>0</ShowGrid>"
               "<ShowPageBreaks>0</ShowPageBreaks><ShowGuides>1</ShowGuides><ShowConnectionPoints>1</ShowConnectionPoints>"
               "<GlueSettings>9</GlueSettings><SnapSettings>65847</SnapSettings><SnapExtensions>34</SnapExtensions>"
               "<DynamicGridEnabled>1</DynamicGridEnabled><TabSplitterPos>0.5</TabSplitterPos></Window></Windows>") % (_num(page_w / 2), _num(page_h / 2))

    ct = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
          "<Types xmlns='http://schemas.openxmlformats.org/package/2006/content-types'>"
          "<Default Extension='rels' ContentType='application/vnd.openxmlformats-package.relationships+xml'/>"
          "<Default Extension='xml' ContentType='application/xml'/>"
          "<Override PartName='/visio/document.xml' ContentType='application/vnd.ms-visio.drawing.main+xml'/>"
          "<Override PartName='/visio/pages/pages.xml' ContentType='application/vnd.ms-visio.pages+xml'/>"
          "<Override PartName='/visio/pages/page1.xml' ContentType='application/vnd.ms-visio.page+xml'/>"
          "<Override PartName='/visio/windows.xml' ContentType='application/vnd.ms-visio.windows+xml'/>"
          "<Override PartName='/docProps/core.xml' ContentType='application/vnd.openxmlformats-package.core-properties+xml'/>"
          "<Override PartName='/docProps/app.xml' ContentType='application/vnd.openxmlformats-officedocument.extended-properties+xml'/>"
          "</Types>")
    rels = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
            "<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>"
            f"<Relationship Id='rId1' Type='{REL_DOC}' Target='visio/document.xml'/>"
            "<Relationship Id='rId2' Type='http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties' Target='docProps/core.xml'/>"
            "<Relationship Id='rId3' Type='http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties' Target='docProps/app.xml'/>"
            "</Relationships>")
    doc_rels = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
                "<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>"
                f"<Relationship Id='rId1' Type='{REL_PAGES}' Target='pages/pages.xml'/>"
                f"<Relationship Id='rId2' Type='{REL_WINDOWS}' Target='windows.xml'/></Relationships>")
    pages_rels = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
                  "<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>"
                  f"<Relationship Id='rId1' Type='{REL_PAGE}' Target='page1.xml'/></Relationships>")
    now = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    core = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
            "<cp:coreProperties xmlns:cp='http://schemas.openxmlformats.org/package/2006/metadata/core-properties' "
            "xmlns:dc='http://purl.org/dc/elements/1.1/' xmlns:dcterms='http://purl.org/dc/terms/' "
            "xmlns:xsi='http://www.w3.org/2001/XMLSchema-instance'>"
            f"<dc:title>{_x(title)}</dc:title><dc:creator>Site Book</dc:creator>"
            f"<dcterms:created xsi:type='dcterms:W3CDTF'>{now}</dcterms:created><dcterms:modified xsi:type='dcterms:W3CDTF'>{now}</dcterms:modified>"
            "</cp:coreProperties>")
    app = ("<?xml version='1.0' encoding='utf-8' standalone='yes'?>\n"
           "<Properties xmlns='http://schemas.openxmlformats.org/officeDocument/2006/extended-properties'>"
           "<Application>Microsoft Visio</Application><Template></Template><AppVersion>16.0000</AppVersion></Properties>")

    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', ct)
        z.writestr('_rels/.rels', rels)
        z.writestr('docProps/core.xml', core)
        z.writestr('docProps/app.xml', app)
        z.writestr('visio/document.xml', document)
        z.writestr('visio/_rels/document.xml.rels', doc_rels)
        z.writestr('visio/windows.xml', windows)
        z.writestr('visio/pages/pages.xml', pages)
        z.writestr('visio/pages/_rels/pages.xml.rels', pages_rels)
        z.writestr('visio/pages/page1.xml', page)
    return {'devices': len(devices), 'links': len(pairs), 'unlinked': len(singles),
            'page_in': (round(page_w, 1), round(page_h, 1))}
