#!/usr/bin/env python3
"""Site Book from the command line:  python3 sitebook_cli.py <capture folder> [-o out.xlsx] [--site NAME]"""
import argparse, datetime as dt, json, os, sys, time
from engine.capture import read_folder
from engine.sitebook import build, write_xlsx
from engine.visio import write_vsdx
from engine.neet import build_book, set_dns
from engine.netcheck import collect_ips, run_checks, ping_available
from engine.precheck import precheck
from engine.neet_writer import write_book
from engine.previous import read_previous
from engine.lld import read_lld, site_title
from engine import racks as rackdraw
from engine import netdia

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('folder')
    ap.add_argument('-o', '--out')
    ap.add_argument('--site', default='')
    ap.add_argument('--no-visio', action='store_true', help='skip the Visio diagram')
    ap.add_argument('--previous', help='a previous site book (.xlsx) to compare with and carry engineer columns from')
    ap.add_argument('--yes', action='store_true', help="don't stop at the capture check (build even if devices are missing)")
    ap.add_argument('--no-check', action='store_true', help='skip the capture check')
    ap.add_argument('--dns', action='store_true', help='DNS lookup and 2 x ping for every IP (needs the site network)')
    ap.add_argument('--settings', help='a settings.json (management VLAN, parking VLAN, IT hostname pattern, EoL PIDs)')
    ap.add_argument('--lld', help='a low-level design workbook (.xlsx): cabinets, PDU feeds and roles for the drawings')
    ap.add_argument('--template', help='your Visio template (.vsdx/.vstx): its Core, Distro and Server Switches pages get filled')
    ap.add_argument('--stencil', action='append', default=[], help='a Visio stencil (.vssx/.vssm) for the rack elevations (repeat for more)')
    ap.add_argument('--no-racks', action='store_true', help="don't draw rack elevations even with --stencil")
    ap.add_argument('--no-netdia', action='store_true', help="don't fill the template even with --template")
    a = ap.parse_args()
    if not os.path.isdir(a.folder):
        sys.exit('Not a folder: %s' % a.folder)
    t0 = time.time()
    settings = json.load(open(a.settings)) if a.settings else None
    devices, notes = read_folder(a.folder)
    if not devices:
        sys.exit('No device captures found in %s' % a.folder)
    for n in notes:
        print('  note:', n)
    if not a.no_check:
        pc = precheck(devices, (settings or {}).get('check_ignore', r'WAP|HOST\d|SRV|ESX'))
        if pc.get('ignored'):
            print('  ignored: ' + ', '.join('%d %s' % (n, k) for k, n in pc['ignored'].items()))
        print('Capture check: %d devices captured' % pc['devices'])
        for m in pc['missing']:
            print('  MISSING  %-34s %-16s %-28s seen on %s' % (m['name'], m['ip'], m['platform'][:28], ', '.join(m['seen_on'][:3])))
        for h in pc['no_config']:
            print('  NO CONFIG  %s' % h)
        for h, c in pc['failed'].items():
            print('  FAILED   %s: %s' % (h, ', '.join(c)))
        for h, c in pc['short'].items():
            print('  SHORT    %s: %s' % (h, ', '.join(c)))
        if pc['problems'] and not a.yes:
            if not sys.stdin.isatty():
                sys.exit('Stopping: %d capture problem(s). Add the missing files to the folder, or run again with --yes to build anyway.' % pc['problems'])
            ans = input('%d problem(s). [c]ontinue with the full site book, or [s]top to add the files? ' % pc['problems']).strip().lower()
            if not ans.startswith('c'):
                sys.exit('Stopped. Add the missing captures to %s and run again.' % a.folder)
        elif not pc['problems']:
            print('  every device seen in CDP/LLDP is captured')
    site = a.site or os.path.basename(os.path.normpath(a.folder))
    caps = sorted(d.captured for d in devices if d.captured)
    cap = caps[0][:10] if caps else ''
    T = build(devices, progress=lambda s, p: print('\r  %-40s %3d%%' % (s[:40], p), end='', flush=True))
    print()
    out = a.out or '%s - IT OT Sitebook %s.xlsx' % (site, dt.datetime.now().strftime('%Y%m%d %H%M'))
    previous = read_previous(a.previous) if a.previous else None
    book = build_book(devices, T, site=site, source=a.folder, captured=cap, settings=settings, previous=previous)
    if a.dns:
        ips = collect_ips(book['sheets'])
        if not ping_available():
            print('  ping is not available here - DNS sheet skipped')
        else:
            t1 = time.time()
            def dprog(step, f):
                left = (time.time() - t1) / f * (1 - f) if f > 0.02 else 0
                print('\r  %-62s %3d%%  about %ds left ' % (step[:62], f * 100, left), end='', flush=True)
            rows = run_checks(ips, workers=int((settings or {}).get('ping_workers', 64)),
                              timeout_ms=int((settings or {}).get('ping_timeout_ms', 1000)), progress=dprog)
            print()
            set_dns(book, rows)
            print('  DNS sheet: %d IPs, %d answered ping, %d with a DNS name' % (
                len(rows), sum(1 for r in rows if r[6] != 'No reply'), sum(1 for r in rows if r[1])))
    write_book(book['sheets'], out)
    if not a.no_visio:
        vout = os.path.splitext(out)[0].replace(' - IT OT Sitebook', ' Topology') + ('' if ' - IT OT Sitebook' in out else ' Topology') + '.vsdx'
        info = write_vsdx(T, vout, site=site, captured=cap)
        print('Visio diagram -> %s  (%d devices, %d links)' % (vout, info['devices'], info['links']))
    lld = read_lld(a.lld) if a.lld else None
    if lld:
        print('Low-level design: %d devices on %s' % (len(lld['equipment']), lld['sheet']))
    title, addr = site_title(lld, site)
    stem = os.path.splitext(out)[0]
    if a.stencil and not a.no_racks:
        res = rackdraw.plan(lld, book['snapshot']['devices'], settings=settings)
        rout = stem.replace(' - IT OT Sitebook', ' Rack Elevations') + ('' if ' - IT OT Sitebook' in out else ' Rack Elevations') + '.vsdx'
        r = rackdraw.draw(res, a.template or a.stencil[0], a.stencil, rout, title, addr, source=(lld or {}).get('file', ''), captured=cap)
        print('Rack elevations -> %s  (%d cabinets, %d OT panels, %d pages; %d not placed)' % (rout, r['racks'], r['panels'], r['pages'], r['unplaced']))
        if r['missing_shapes']:
            print('  no shape for: %s (drawn as labelled boxes)' % ', '.join(r['missing_shapes']))
    if a.template and not a.no_netdia:
        nout = stem.replace(' - IT OT Sitebook', ' Network Diagram') + ('' if ' - IT OT Sitebook' in out else ' Network Diagram') + '.vsdx'
        n = netdia.fill(a.template, nout, netdia.Site(T, lld, book['snapshot']['devices'], devices, settings=settings), title=title)
        print('Network diagram -> %s  (%s)' % (nout, ', '.join(n['pages'])))
        for note in n['notes']:
            print('  ' + note)
    print('%d devices -> %s  (%.1f s)' % (len(devices), out, time.time() - t0))
    for check, n, sheet in T['_issues'].rows:
        if n and check != 'Devices captured':
            print('  %-45s %6s   see %s' % (check, n, sheet))

if __name__ == '__main__':
    main()
