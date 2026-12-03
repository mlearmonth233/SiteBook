"""Site Book - turn a folder of Cisco captures into an Excel site book, in your browser.

    python3 app.py                 start it, then open http://127.0.0.1:8080
    python3 app.py --port 8090     another port

There is no login: it listens on this computer only (127.0.0.1), so nothing else on the network can reach it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import traceback
import uuid
import zipfile

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from engine.capture import read_folder          # noqa: E402
from engine.sitebook import build, write_xlsx
from engine.visio import write_vsdx
from engine.neet import build_book, set_dns, DEFAULTS as NEET_DEFAULTS
from engine.netcheck import collect_ips, run_checks, ping_available
from engine.precheck import precheck, merge_devices
from engine.neet_writer import write_book
from engine.previous import read_previous    # noqa: E402
from engine.lld import read_lld, site_title
from engine.naming import parse_codes, codes_text
from engine import racks as rackdraw
from engine import netdia

VERSION = '1.8.1'
DATA = os.environ.get('SITEBOOK_DATA', os.path.join(HERE, 'data'))
RUNS = os.path.join(DATA, 'runs')
VISIO = os.path.join(DATA, 'visio')       # your Visio template and stencils (Settings) - kept here, never in the code folder
MAX_UPLOAD = 1024 * 1024 * 1024           # 1 GB zip
MAX_UNZIPPED = 4 * 1024 * 1024 * 1024     # 4 GB once unpacked
MAX_FILES = 20000
PREVIEW_ROWS = 500
RUN_ID = re.compile(r'^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$')

app = Flask(__name__, template_folder=os.path.join(HERE, 'web', 'templates'), static_folder=os.path.join(HERE, 'web', 'static'))
app.config.update(MAX_CONTENT_LENGTH=MAX_UPLOAD, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  PERMANENT_SESSION_LIFETIME=dt.timedelta(days=30))
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


# ======================================================================================================= storage
def _private(path: str) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | (stat.S_IXUSR if os.path.isdir(path) else 0))
    except OSError:
        pass


def init_storage() -> None:
    os.makedirs(RUNS, exist_ok=True)
    _private(DATA)
    key = os.path.join(DATA, 'secret.key')
    if not os.path.exists(key):
        with open(key, 'wb') as fh:
            fh.write(secrets.token_bytes(32))
        _private(key)
    app.secret_key = open(key, 'rb').read()


def run_dir(rid: str) -> str:
    if not RUN_ID.match(rid or ''):
        abort(404)
    return os.path.join(RUNS, rid)


def run_meta(rid: str) -> dict:
    try:
        return json.load(open(os.path.join(run_dir(rid), 'run.json')))
    except (OSError, ValueError):
        return {}


def save_meta(rid: str, meta: dict) -> None:
    p = os.path.join(run_dir(rid), 'run.json')
    json.dump(meta, open(p + '.tmp', 'w'), indent=1, default=str)
    os.replace(p + '.tmp', p)


# ======================================================================================================= security
def csrf_token() -> str:
    if '_csrf' not in session:
        session['_csrf'] = secrets.token_urlsafe(32)
    return session['_csrf']


app.jinja_env.globals['csrf_token'] = csrf_token
app.jinja_env.globals['VERSION'] = VERSION


LOCAL_HOSTS = {'127.0.0.1', 'localhost', '[::1]'}


@app.before_request
def guards():
    # No login: the app only listens on this computer. These two checks stop web pages you visit from using it:
    # the Host check blocks DNS-rebinding tricks, the CSRF token blocks forms posted from other sites.
    host = (request.host or '').rsplit(':', 1)[0].lower()
    if host not in LOCAL_HOSTS:
        abort(403, 'Open the app at http://127.0.0.1:%s' % (request.host.rsplit(':', 1)[-1]))
    if request.method == 'POST':
        sent = request.form.get('_csrf') or request.headers.get('X-CSRF') or ''
        if not session.get('_csrf') or not hmac.compare_digest(sent, session['_csrf']):
            abort(400, 'This form has expired - reload the page and try again.')
    return None


@app.after_request
def headers(resp):
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers.setdefault('Content-Security-Policy', "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:")
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/run/<rid>/visio')
def download_visio(rid):
    meta = run_meta(rid)
    if meta.get('state') != 'done' or not meta.get('visio'):
        abort(404, 'This run has no Visio diagram. Build the site book again to get one.')
    return send_file(os.path.join(run_dir(rid), meta['visio']), as_attachment=True, download_name=meta['visio'],
                     mimetype='application/vnd.ms-visio.drawing')


@app.route('/run/<rid>/file/<kind>')
def download_drawing(rid, kind):
    meta = run_meta(rid)
    if kind not in ('racks', 'netdia') or meta.get('state') != 'done' or not meta.get(kind):
        abort(404, 'This run has no %s.' % {'racks': 'rack elevations', 'netdia': 'network diagram'}.get(kind, 'file of that kind'))
    path = os.path.join(run_dir(rid), meta[kind])
    if not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=meta[kind], mimetype='application/vnd.ms-visio.drawing')


@app.route('/login')
@app.route('/setup')
def old_pages():
    return redirect(url_for('index'))       # these went when the login was removed; old bookmarks land on the start page


@app.route('/favicon.ico')
def favicon():
    return redirect(url_for('static', filename='icon.svg'))


@app.route('/guide')
def guide():
    resp = send_file(os.path.join(HERE, 'GUIDE.html'), mimetype='text/html', max_age=0)
    # the guide is one self-contained page: allow its inline styles and (online only) its web font, still no scripts
    resp.headers['Content-Security-Policy'] = ("default-src 'none'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                               "font-src https://fonts.gstatic.com; img-src 'self' data:")
    return resp


@app.route('/settings', methods=['GET', 'POST'])
def settings():
    s = load_settings()
    if request.method == 'POST':
        f = request.form
        for key, label in (('check_ignore', 'capture check ignore list'), ('it_host_pattern', 'IT hostname pattern'),
                           ('ot_host_pattern', 'OT hostname pattern')):
            try:
                re.compile(f.get(key, '') or 'x')
            except re.error as e:
                flash('The %s is not a valid regular expression: %s' % (label, e), 'error')
                return redirect(url_for('settings'))
        try:
            codes = parse_codes(f.get('role_codes', ''))
        except ValueError as e:
            flash('Role codes: %s' % e, 'error')
            return redirect(url_for('settings'))
        new = {'mgmt_vlan': re.sub(r'\D', '', f.get('mgmt_vlan', '')) or NEET_DEFAULTS['mgmt_vlan'],
               'parking_vlan': re.sub(r'\D', '', f.get('parking_vlan', '')) or NEET_DEFAULTS['parking_vlan'],
               'it_host_pattern': f.get('it_host_pattern', '').strip() or NEET_DEFAULTS['it_host_pattern'],
               'ot_host_pattern': f.get('ot_host_pattern', '').strip(),
               'role_codes': codes_text(codes) if codes else NEET_DEFAULTS['role_codes'],
               'unused_min_days': int(re.sub(r'\D', '', f.get('unused_min_days', '')) or NEET_DEFAULTS['unused_min_days']),
               'eol_pids': sorted({p.strip() for p in re.split(r'[\s,]+', f.get('eol_pids', '')) if p.strip()}),
               'check_ignore': f.get('check_ignore', '').strip(),
               'ping_workers': min(256, max(1, int(re.sub(r'\D', '', f.get('ping_workers', '')) or 64))),
               'ping_timeout_ms': min(5000, max(200, int(re.sub(r'\D', '', f.get('ping_timeout_ms', '')) or 1000)))}
        with open(os.path.join(DATA, 'settings.json'), 'w') as fh:
            json.dump(new, fh, indent=1)
        flash('Saved. New builds use these rules.', 'ok')
        return redirect(url_for('settings'))
    return render_template('settings.html', data_dir=DATA, s=s, vf=visio_files())


# ------------------------------------------------------------------------------------------- Visio template / stencils
def visio_files() -> dict:
    """{'template': {...} | None, 'stencils': [{...}]}: each with path, name (as uploaded), size, masters, added"""
    try:
        idx = json.load(open(os.path.join(VISIO, 'files.json')))
    except (OSError, ValueError):
        idx = {}
    out = {'template': None, 'stencils': []}
    t = idx.get('template')
    if t and os.path.exists(os.path.join(VISIO, t['file'])):
        out['template'] = dict(t, path=os.path.join(VISIO, t['file']))
    for st in idx.get('stencils', []):
        if os.path.exists(os.path.join(VISIO, st['file'])):
            out['stencils'].append(dict(st, path=os.path.join(VISIO, st['file'])))
    return out


def _save_visio_index(vf: dict) -> None:
    os.makedirs(VISIO, exist_ok=True)
    _private(VISIO)
    clean = {'template': ({k: v for k, v in vf['template'].items() if k != 'path'} if vf['template'] else None),
             'stencils': [{k: v for k, v in x.items() if k != 'path'} for x in vf['stencils']]}
    with open(os.path.join(VISIO, 'files.json'), 'w') as fh:
        json.dump(clean, fh, indent=1)


def _check_visio(path: str, kind: str) -> int:
    """how many shapes (masters) the file has; ValueError if it isn't a Visio 2013+ drawing / stencil"""
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            masters = z.read('visio/masters/masters.xml').decode('utf-8', 'replace').count('<Master ') if 'visio/masters/masters.xml' in names else 0
    except zipfile.BadZipFile:
        raise ValueError('That is not a Visio 2013 or later file. Open it in Visio and use Save As .%s.' % ('vsdx' if kind == 'template' else 'vssx'))
    if 'visio/document.xml' not in names:
        raise ValueError('That file has no Visio document in it.')
    if kind == 'stencil' and not masters:
        raise ValueError('That stencil has no shapes in it.')
    return masters


@app.route('/settings/visio', methods=['POST'])
def settings_visio():
    vf = visio_files()
    os.makedirs(VISIO, exist_ok=True)
    added = []
    try:
        t = request.files.get('template')
        if t and t.filename:
            ext = os.path.splitext(t.filename)[1].lower()
            if ext not in ('.vsdx', '.vstx', '.vsdm', '.vstm'):
                raise ValueError('The template must be a .vsdx or .vstx file (Visio 2013 or later).')
            tmp = os.path.join(VISIO, 'upload.tmp')
            t.save(tmp)
            n = _check_visio(tmp, 'template')
            if vf['template']:
                try:
                    os.remove(vf['template']['path'])
                except OSError:
                    pass
            fname = 'template' + ext
            os.replace(tmp, os.path.join(VISIO, fname))
            vf['template'] = {'file': fname, 'name': os.path.basename(t.filename.replace('\\', '/'))[:120], 'masters': n,
                              'size': os.path.getsize(os.path.join(VISIO, fname)), 'added': dt.datetime.now().isoformat(timespec='seconds'),
                              'path': os.path.join(VISIO, fname)}
            added.append(vf['template']['name'])
        for f in request.files.getlist('stencils'):
            if not f or not f.filename:
                continue
            name = os.path.basename(f.filename.replace('\\', '/'))[:120]
            ext = os.path.splitext(name)[1].lower()
            if ext not in ('.vssx', '.vssm'):
                raise ValueError('%s: stencils must be .vssx or .vssm (Visio 2013 or later). Open an old .vss in Visio and Save As .vssx.' % name)
            tmp = os.path.join(VISIO, 'upload.tmp')
            f.save(tmp)
            n = _check_visio(tmp, 'stencil')
            old = next((x for x in vf['stencils'] if x['name'].lower() == name.lower()), None)
            fname = old['file'] if old else 'stencil-%s%s' % (uuid.uuid4().hex[:8], ext)
            os.replace(tmp, os.path.join(VISIO, fname))
            entry = {'file': fname, 'name': name, 'masters': n, 'size': os.path.getsize(os.path.join(VISIO, fname)),
                     'added': dt.datetime.now().isoformat(timespec='seconds'), 'path': os.path.join(VISIO, fname)}
            vf['stencils'] = [x for x in vf['stencils'] if x is not old] + [entry]
            added.append(name)
    except ValueError as e:
        try:
            os.remove(os.path.join(VISIO, 'upload.tmp'))
        except OSError:
            pass
        flash(str(e), 'error')
        return redirect(url_for('settings') + '#visio')
    _save_visio_index(vf)
    flash(('Added %s.' % ', '.join(added)) if added else 'Choose a template or stencils to add.', 'ok' if added else 'error')
    return redirect(url_for('settings') + '#visio')


@app.route('/settings/visio/remove', methods=['POST'])
def settings_visio_remove():
    vf = visio_files()
    what = request.form.get('what', '')
    if what == 'template' and vf['template']:
        try:
            os.remove(vf['template']['path'])
        except OSError:
            pass
        flash('Removed the template %s.' % vf['template']['name'], 'ok')
        vf['template'] = None
    else:
        st = next((x for x in vf['stencils'] if x['file'] == what), None)
        if st:
            try:
                os.remove(st['path'])
            except OSError:
                pass
            vf['stencils'] = [x for x in vf['stencils'] if x is not st]
            flash('Removed the stencil %s.' % st['name'], 'ok')
    _save_visio_index(vf)
    return redirect(url_for('settings') + '#visio')


# ======================================================================================================= runs
def list_runs() -> list[dict]:
    out = []
    for rid in sorted(os.listdir(RUNS), reverse=True) if os.path.isdir(RUNS) else []:
        if RUN_ID.match(rid):
            m = run_meta(rid)
            if m:
                with _lock:
                    if rid in _jobs:
                        m.update(_jobs[rid])
                out.append(m)
    return out


@app.route('/')
def index():
    return render_template('index.html', runs=list_runs()[:12])


@app.route('/history')
def history():
    return render_template('history.html', runs=list_runs())


def _safe_unzip(zpath: str, dest: str) -> None:
    with zipfile.ZipFile(zpath) as z:
        infos = z.infolist()
        if len(infos) > MAX_FILES:
            raise ValueError('The zip holds more than %d files.' % MAX_FILES)
        if sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise ValueError('The zip unpacks to more than 4 GB.')
        root = os.path.realpath(dest)
        for i in infos:
            name = i.filename.replace('\\', '/')
            if i.is_dir() or name.startswith('__MACOSX/') or os.path.basename(name).startswith('._'):
                continue
            target = os.path.realpath(os.path.join(dest, name))
            if not target.startswith(root + os.sep):
                raise ValueError('The zip has a file outside its own folder: %s' % i.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(i) as src, open(target, 'wb') as out:
                shutil.copyfileobj(src, out)


def _save_upload(src, up, picked):
    """a zip or a browser folder pick, saved under src; returns (folder, description)"""
    if up and up.filename:
        if not up.filename.lower().endswith('.zip'):
            raise ValueError('Upload a .zip of the capture folder.')
        os.makedirs(src, exist_ok=True)
        zp = src + '.zip'
        up.save(zp)
        _safe_unzip(zp, src)
        os.remove(zp)
        return src, up.filename
    root = os.path.realpath(src)
    n = 0
    for f in picked[:MAX_FILES]:
        rel = f.filename.replace('\\', '/').lstrip('/')
        if os.path.basename(rel).startswith('.'):
            continue
        target = os.path.realpath(os.path.join(src, rel))
        if not target.startswith(root + os.sep):
            raise ValueError('A file name points outside the folder: %s' % f.filename)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        f.save(target)
        n += 1
    if not n:
        raise ValueError('No files were chosen.')
    return src, picked[0].filename.replace('\\', '/').split('/')[0] + ' (%d files)' % len(picked)


@app.route('/new', methods=['GET', 'POST'])
def new_run():
    if request.method == 'GET':
        return render_template('new.html', vf=visio_files())
    ajax = request.headers.get('X-Requested-With') == 'SiteBook'     # the page's upload script; plain forms still work
    site = re.sub(r'[^\w .()&+-]', '', request.form.get('site', '')).strip()[:80]
    folder = request.form.get('folder', '').strip().strip('"').strip("'")
    up = request.files.get('zip')
    picked = [f for f in request.files.getlist('files') if f and f.filename]
    prev_up = request.files.get('previous')
    want_dns = request.form.get('dns') == '1'
    want_check = ('1' in request.form.getlist('check')) if 'check' in request.form else True
    lld_up = request.files.get('lld')
    want_racks = request.form.get('racks') == '1'
    want_netdia = request.form.get('netdia') == '1'
    rid = dt.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
    d = os.path.join(RUNS, rid)
    os.makedirs(d)
    meta = {'id': rid, 'site': site or 'Site', 'started': dt.datetime.now().isoformat(timespec='seconds'),
            'state': 'queued', 'step': 'Queued', 'pct': 0, 'dns': want_dns, 'check': want_check,
            'want_racks': want_racks, 'want_netdia': want_netdia}
    try:
        if (up and up.filename) or picked:
            meta['input'], meta['source'] = _save_upload(os.path.join(d, 'captures'), up, picked)
        elif folder:
            folder = os.path.expanduser(folder)
            if not os.path.isdir(folder):
                raise ValueError('No such folder on this computer: %s' % folder)
            meta['source'] = folder
            meta['input'] = folder
        else:
            raise ValueError('Choose a zip of the captures or give the folder they are in.')
    except (ValueError, zipfile.BadZipFile) as e:
        shutil.rmtree(d, ignore_errors=True)
        msg = str(e) if not isinstance(e, zipfile.BadZipFile) else 'That file is not a zip (or it is damaged).'
        if ajax:
            return jsonify({'error': msg}), 400
        flash(msg, 'error')
        return redirect(url_for('new_run'))
    if prev_up and prev_up.filename:
        if not prev_up.filename.lower().endswith(('.xlsx', '.xlsm')):
            shutil.rmtree(d, ignore_errors=True)
            msg = 'The previous site book must be an .xlsx file.'
            if ajax:
                return jsonify({'error': msg}), 400
            flash(msg, 'error')
            return redirect(url_for('new_run'))
        pp = os.path.join(d, 'previous.xlsx')
        prev_up.save(pp)
        meta['previous_file'] = pp
        meta['previous_name'] = os.path.basename(prev_up.filename.replace('\\', '/'))[:120]
    if lld_up and lld_up.filename:
        if not lld_up.filename.lower().endswith(('.xlsx', '.xlsm')):
            shutil.rmtree(d, ignore_errors=True)
            msg = 'The low-level design must be an .xlsx file.'
            if ajax:
                return jsonify({'error': msg}), 400
            flash(msg, 'error')
            return redirect(url_for('new_run'))
        lp = os.path.join(d, 'lld.xlsx')
        lld_up.save(lp)
        meta['lld_file'] = lp
        meta['lld_name'] = os.path.basename(lld_up.filename.replace('\\', '/'))[:120]
    save_meta(rid, meta)
    with _lock:
        _jobs[rid] = {'state': 'queued', 'step': 'Queued', 'pct': 0}
    threading.Thread(target=_work, args=(rid,), daemon=True).start()
    if ajax:
        return jsonify({'url': url_for('run_page', rid=rid)})
    return redirect(url_for('run_page', rid=rid))


def load_settings() -> dict:
    """site book rules (management VLAN, parking VLAN, IT hostname pattern, EoL PIDs), editable on Settings"""
    s = dict(NEET_DEFAULTS)
    try:
        s.update(json.load(open(os.path.join(DATA, 'settings.json'))))
    except (OSError, ValueError):
        pass
    return s



def _previous_for(meta, rid):
    """the book to compare with: an uploaded previous site book, else the last finished run of the same site"""
    up = meta.get('previous_file')
    if up and os.path.exists(up):
        try:
            snap = read_previous(up)
            snap['name'] = meta.get('previous_name') or snap['name']
            return snap, 'Compared with %s (uploaded)' % snap['name']
        except Exception as e:
            return None, 'Could not read the previous site book: %s' % e
        finally:
            try:
                os.remove(up)
            except OSError:
                pass
    for other in sorted(os.listdir(RUNS), reverse=True):
        if other >= rid or not RUN_ID.match(other):
            continue
        m = run_meta(other)
        if m.get('state') == 'done' and m.get('site', '').strip().lower() == meta['site'].strip().lower():
            p = os.path.join(run_dir(other), 'snapshot.json')
            if os.path.exists(p):
                snap = json.load(open(p))
                snap['name'] = m.get('file') or other
                return snap, 'Compared with the previous run of this site (%s)' % m.get('started', '').replace('T', ' ')
    return None, 'No previous book to compare with'


def _read_inputs(meta):
    """the capture folder plus any files added at the capture check; one device per hostname (newest wins)"""
    lists, notes = [], []
    for folder in [meta['input']] + list(meta.get('extra_inputs', [])):
        if os.path.isdir(folder):
            devs, n = read_folder(folder)
            lists.append(devs)
            notes += n
    return merge_devices(lists), notes


def _start(rid, meta):
    meta.update(state='queued', step='Queued', pct=0)
    save_meta(rid, meta)
    with _lock:
        _jobs[rid] = {'state': 'queued', 'step': 'Queued', 'pct': 0}
    threading.Thread(target=_work, args=(rid,), daemon=True).start()


@app.route('/run/<rid>/review', methods=['POST'])
def review_run(rid):
    """the capture check's answers: continue, re-check, add files, cancel"""
    meta = run_meta(rid)
    if not meta or meta.get('state') != 'review':
        abort(404)
    act = request.form.get('action')
    if act == 'cancel':
        shutil.rmtree(run_dir(rid), ignore_errors=True)
        flash('Cancelled - nothing was built.', 'ok')
        return redirect(url_for('new_run'))
    if act == 'continue':
        meta['checked_ok'] = True
        meta['continued_with'] = len(meta.get('precheck', {}).get('missing', []))
    elif act == 'add':
        up = request.files.get('zip')
        picked = [f for f in request.files.getlist('files') if f and f.filename]
        try:
            n = len(meta.get('extra_inputs', [])) + 1
            folder, desc = _save_upload(os.path.join(run_dir(rid), 'added_%d' % n), up, picked)
        except (ValueError, zipfile.BadZipFile) as e:
            flash(str(e) if not isinstance(e, zipfile.BadZipFile) else 'That file is not a zip (or it is damaged).', 'error')
            return redirect(url_for('run_page', rid=rid))
        meta.setdefault('extra_inputs', []).append(folder)
        meta['source'] = meta.get('source', '') + ' + ' + desc
        flash('Added %s - checking again.' % desc, 'ok')
    elif act != 'recheck':
        abort(400)
    _start(rid, meta)
    return redirect(url_for('run_page', rid=rid))


def _drawings(meta, d, fname, T, book, devices, cap, prog):
    """rack elevations and the network diagram on your own template (Settings), when asked for"""
    if not (meta.get('want_racks') or meta.get('want_netdia')):
        return
    lld = None
    if meta.get('lld_file') and os.path.exists(meta['lld_file']):
        try:
            lld = read_lld(meta['lld_file'])
            lld['file'] = meta.get('lld_name') or lld['file']
            meta['lld_info'] = {'devices': len(lld['equipment']), 'sheet': lld['sheet']}
        except Exception as e:
            meta['lld_note'] = 'Could not read the low-level design: %s' % e
    vf = visio_files()
    title, addr = site_title(lld, meta['site'])
    if meta.get('want_racks'):
        if not vf['stencils']:
            meta['racks_note'] = 'Rack elevations need your stencils - add them on Settings.'
        else:
            prog('Drawing the rack elevations', 96.4)
            try:
                res = rackdraw.plan(lld, book['snapshot']['devices'], settings=load_settings())
                base = vf['template']['path'] if vf['template'] else vf['stencils'][0]['path']
                rname = fname.replace(' - IT OT Sitebook ', ' Rack Elevations ')[:-5] + '.vsdx'
                meta['racks_info'] = rackdraw.draw(res, base, [x['path'] for x in vf['stencils']], os.path.join(d, rname), title, addr,
                                                   source=(lld or {}).get('file', ''), captured=cap)
                meta['racks'] = rname
            except Exception as e:
                meta['racks_note'] = 'The rack elevations stopped: %s' % e
                meta['racks_trace'] = traceback.format_exc()[-2000:]
    if meta.get('want_netdia'):
        if not vf['template']:
            meta['netdia_note'] = 'The network diagram needs your Visio template - add it on Settings.'
        else:
            prog('Filling your network diagram template', 97.2)
            try:
                site_obj = netdia.Site(T, lld, book['snapshot']['devices'], devices, settings=load_settings())
                nname = fname.replace(' - IT OT Sitebook ', ' Network Diagram ')[:-5] + '.vsdx'
                meta['netdia_info'] = netdia.fill(vf['template']['path'], os.path.join(d, nname), site_obj, title=title)
                meta['netdia'] = nname
            except Exception as e:
                meta['netdia_note'] = 'The network diagram stopped: %s' % e
                meta['netdia_trace'] = traceback.format_exc()[-2000:]


def _work(rid: str) -> None:
    meta = run_meta(rid)
    d = run_dir(rid)
    t0 = time.time()
    def prog(step, pct, eta=None):
        with _lock:
            pct = max(pct, _jobs.get(rid, {}).get('pct', 0))           # never goes backwards
            _jobs[rid] = {'state': 'running', 'step': step, 'pct': round(pct, 1), 'elapsed': round(time.time() - t0, 1),
                          'eta': None if eta is None else round(eta, 1)}

    class Phase:
        """a stage with its own share of the bar and its own time-left estimate (from its own pace)"""
        def __init__(self, lo, hi, after=0.0):
            self.lo, self.hi, self.after, self.t = lo, hi, after, time.time()

        def __call__(self, step, frac):
            frac = min(max(frac, 0.0), 1.0)
            spent = time.time() - self.t
            eta = None
            if frac > 0.02 and spent > 1:
                total = spent / frac
                after = self.after(total) if callable(self.after) else self.after
                eta = total * (1 - frac) + after
            prog(step, self.lo + (self.hi - self.lo) * frac, eta)

    # expected time of the later stages, scaled from how long the parse took (measured: sheets 0.6x, writing 1.0x)
    est = {'dns': 0.0}
    def dns_guess(n_ips):
        s_ = load_settings()
        return n_ips * (1.0 + int(s_.get('ping_timeout_ms', 1000)) / 1000) / max(1, int(s_.get('ping_workers', 64))) + 2 if meta.get('dns') else 0.0
    try:
        prog('Reading captures', 1)
        devices, notes = _read_inputs(meta)
        if not devices:
            raise ValueError('No device captures found in %s.' % meta['source'])
        if meta.get('check') and not meta.get('checked_ok'):
            prog('Checking every device seen in CDP/LLDP has a capture', 1.5)
            pc = precheck(devices, load_settings().get('check_ignore', ''))
            pc['notes'] = notes
            pc['checked'] = dt.datetime.now().isoformat(timespec='seconds')
            meta['precheck'] = pc
            if pc['problems']:
                meta.update(state='review', step='Waiting for you: captures to check', pct=0)
                save_meta(rid, meta)
                with _lock:
                    _jobs.pop(rid, None)
                return                                   # the run page asks: add files, re-check, continue or cancel
            meta['checked_ok'] = True
        captured = sorted(x.captured for x in devices if x.captured)
        cap = (captured[0][:10] + (' to ' + captured[-1][:10] if captured[-1][:10] != captured[0][:10] else '')) if captured else ''
        # rough IP count for the DNS estimate: one per device plus the ARP entries in the captures
        arp_guess = sum(x.output('show ip arp').count('\n') for x in devices) + len(devices)
        est['dns'] = dns_guess(arp_guess * 0.5)
        parse = Phase(2, 38, after=lambda total: total * 1.6 + est['dns'])
        T = build(devices, progress=lambda s, p: parse(s, p / 100))     # reading 0-2%, parse 2-38%, sheets 38-58%, (DNS 58-85%), writing -96%
        parse_time = time.time() - parse.t
        previous, prev_note = _previous_for(meta, rid)
        meta['previous'] = prev_note
        book = build_book(devices, T, site=meta['site'], source=meta['source'], captured=cap, settings=load_settings(),
                          previous=previous, progress=lambda s, p, ph=Phase(38, 58, after=lambda total: parse_time + est['dns']): ph(s, p / 100))
        write_from = 58
        if meta.get('dns'):
            ips = collect_ips(book['sheets'])
            if not ping_available():
                set_dns(book, [], 'ping is not available on this computer, so the DNS / ping step was skipped.')
            else:
                prog('DNS + ping: starting on %s IPs' % format(len(ips), ','), 58)
                s_ = load_settings()
                rows = run_checks(ips, pings=2, workers=int(s_.get('ping_workers', 64)), timeout_ms=int(s_.get('ping_timeout_ms', 1000)),
                                  progress=Phase(58, 85, after=parse_time))
                answered = sum(1 for r in rows if r[11] != 'No reply')
                named = sum(1 for r in rows if r[6])
                set_dns(book, rows)
                meta['dns_info'] = {'ips': len(rows), 'answered': answered, 'named': named}
            write_from = 85
        prog('Writing the workbook', write_from)
        fname = re.sub(r'[^\w .()&+-]', '_', '%s - IT OT Sitebook %s.xlsx' % (meta['site'], dt.datetime.now().strftime('%Y%m%d %H%M')))
        write_book(book['sheets'], os.path.join(d, fname), progress=Phase(write_from, 96, after=1.0))
        json.dump(book['snapshot'], open(os.path.join(d, 'snapshot.json'), 'w'), default=str)
        prog('Drawing the Visio diagram', 96)
        vname = fname.replace(' - IT OT Sitebook ', ' Topology ')[:-5] + '.vsdx'
        meta['visio_info'] = write_vsdx(T, os.path.join(d, vname), site=meta['site'], captured=cap)
        meta['visio'] = vname
        _drawings(meta, d, fname, T, book, devices, cap, prog)
        prog('Saving the preview', 98)
        preview = {}
        for k, sh in book['sheets'].items():
            if sh.header_row:
                cols, rows = [str(c) if c not in (None, '') else '' for c in sh.headers], sh.rows
            else:
                width = max((len(r) for r in sh.grid), default=1)
                cols, rows = [''] * width, sh.grid
            preview[k] = {'columns': cols, 'rows': rows[:PREVIEW_ROWS], 'total': len(rows), 'note': sh.note}
        json.dump(preview, open(os.path.join(d, 'preview.json'), 'w'), default=str)
        meta.update(state='done', step='Done', pct=100, file=fname, devices=len(devices), notes=notes, captured=cap,
                    seconds=round(time.time() - t0, 1), finished=dt.datetime.now().isoformat(timespec='seconds'),
                    issues=T['_issues'].rows, sheets=[[k, len(sh.rows) if sh.header_row else len(sh.grid)] for k, sh in book['sheets'].items()],
                    platforms=T['_platforms'].rows,
                    cli_problems=[[r[0], r[6]] for r in T['CLI check'].rows if r[6]])
    except Exception as e:
        meta.update(state='failed', step='Failed', pct=100, error=str(e),
                    trace=traceback.format_exc()[-3000:], finished=dt.datetime.now().isoformat(timespec='seconds'))
    if meta.get('state') in ('done', 'failed') and meta.get('lld_file'):
        try:
            os.remove(meta['lld_file'])
        except OSError:
            pass
        meta['lld_file'] = ''
    for key in ('input',):
        if meta.get(key, '').startswith(d):
            shutil.rmtree(meta[key], ignore_errors=True)     # uploaded captures are not kept
            meta[key] = '(uploaded - deleted after the build)'
    for extra in meta.get('extra_inputs', []):
        if extra.startswith(d):
            shutil.rmtree(extra, ignore_errors=True)
    if meta.get('extra_inputs'):
        meta['extra_inputs'] = []
    save_meta(rid, meta)
    with _lock:
        _jobs.pop(rid, None)


@app.route('/run/<rid>')
def run_page(rid):
    meta = run_meta(rid)
    if not meta:
        abort(404)
    with _lock:
        if rid in _jobs:
            meta.update(_jobs[rid])
    return render_template('run.html', run=meta)


@app.route('/api/run/<rid>')
def run_status(rid):
    meta = run_meta(rid)
    if not meta:
        abort(404)
    with _lock:
        if rid in _jobs:
            meta.update(_jobs[rid])
    return jsonify({k: meta.get(k) for k in ('state', 'step', 'pct', 'elapsed', 'eta', 'error')})


@app.route('/api/run/<rid>/sheet/<name>')
def run_sheet(rid, name):
    p = os.path.join(run_dir(rid), 'preview.json')
    if not os.path.exists(p):
        abort(404)
    data = json.load(open(p))
    if name not in data:
        abort(404)
    return jsonify(data[name])


@app.route('/run/<rid>/download')
def download(rid):
    meta = run_meta(rid)
    if meta.get('state') != 'done':
        abort(404)
    path = os.path.join(run_dir(rid), meta['file'])
    if not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=meta['file'])


@app.route('/run/<rid>/delete', methods=['POST'])
def delete_run(rid):
    with _lock:
        if rid in _jobs:
            flash('That run is still going.', 'error')
            return redirect(url_for('history'))
    shutil.rmtree(run_dir(rid), ignore_errors=True)
    flash('Run deleted.', 'ok')
    return redirect(url_for('history'))


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
def http_error(e):
    msg = getattr(e, 'description', str(e))
    if getattr(e, 'code', 0) == 413:
        msg = 'That upload is bigger than 1 GB.'
    return render_template('error.html', code=getattr(e, 'code', 500), message=msg), getattr(e, 'code', 500)


# ======================================================================================================= start
def main():
    ap = argparse.ArgumentParser(description='Site Book - Cisco captures to an Excel site book, in your browser.')
    ap.add_argument('--port', type=int, default=8080)
    ap.add_argument('--no-browser', action='store_true')
    a = ap.parse_args()
    init_storage()
    url = 'http://127.0.0.1:%d' % a.port
    print('Site Book %s - open %s   (Ctrl+C to stop)' % (VERSION, url))
    if not a.no_browser:
        threading.Timer(1.2, lambda: __import__('webbrowser').open(url)).start()
    from werkzeug.serving import run_simple
    run_simple('127.0.0.1', a.port, app, threaded=True, use_reloader=False)


if __name__ == '__main__':
    main()
