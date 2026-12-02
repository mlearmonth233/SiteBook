// Site Book - page behaviour (no inline scripts: the pages run under a strict Content-Security-Policy)
(function () {
  'use strict';

  // confirm before destructive buttons
  document.querySelectorAll('form.confirm').forEach(function (f) {
    f.addEventListener('submit', function (e) {
      if (!window.confirm(f.dataset.confirm || 'Are you sure?')) e.preventDefault();
    });
  });

  // ---- a progress panel: percentage, bar, time left (smoothed, counts down between updates), elapsed
  function fmt(sec) {
    sec = Math.max(0, Math.round(sec));
    if (sec < 60) return sec + ' s';
    var m = Math.floor(sec / 60), s = sec % 60;
    if (m < 60) return m + ' min ' + (s < 10 ? '0' : '') + s + ' s';
    return Math.floor(m / 60) + ' h ' + (m % 60) + ' min';
  }
  function Panel(el) {
    var pctEl = el.querySelector('.pct'), etaEl = el.querySelector('.eta'), fill = el.querySelector('.fill');
    var stepEl = el.querySelector('.step'), elEl = el.querySelector('.elapsed');
    var eta = null, at = 0, elapsed = 0, elAt = 0, pct = 0, timer = null;
    function paint() {
      var now = Date.now() / 1000;
      var e = elapsed + (elAt ? now - elAt : 0);
      elEl.textContent = e >= 1 ? fmt(e) + ' elapsed' : '';
      if (pct >= 100) { etaEl.textContent = 'Finishing...'; return; }
      if (eta === null) { etaEl.textContent = 'Working out the time left...'; return; }
      var left = eta - (now - at);
      etaEl.textContent = left < 1.5 ? 'Almost done' : 'About ' + fmt(left) + ' left';
    }
    return {
      // p = percent 0-100, e = seconds since it started, step = what it is doing
      update: function (p, e, step, serverEta) {
        var now = Date.now() / 1000;
        pct = Math.max(pct, p || 0);
        elapsed = e; elAt = now;
        pctEl.textContent = Math.floor(pct) + '%';
        fill.style.width = pct + '%';
        if (step !== undefined) stepEl.textContent = step;
        if (typeof serverEta === 'number') {          // the app knows each stage's own pace (DNS + ping, writing)
          eta = eta === null ? serverEta : 0.5 * Math.max(0, eta - (now - at)) + 0.5 * serverEta;
          at = now;
        } else if (pct >= 3 && e >= 1 && pct < 100) {
          var est = e * (100 - pct) / pct;
          if (eta === null) eta = est;
          else eta = 0.6 * Math.max(0, eta - (now - at)) + 0.4 * est;   // smooth the jumps
          at = now;
        }
        paint();
        if (!timer) timer = setInterval(paint, 250);
      },
      stop: function () { if (timer) clearInterval(timer); timer = null; }
    };
  }

  // ---- new run: file count; upload with its own progress bar
  var files = document.getElementById('files');
  if (files) {
    files.addEventListener('change', function () {
      var n = files.files.length, size = 0;
      for (var i = 0; i < n; i++) size += files.files[i].size;
      document.getElementById('filecount').textContent = n ? n + ' files chosen (' + (size / 1048576).toFixed(1) + ' MB)' : '';
    });
  }
  var form = document.getElementById('newform');
  if (form && window.FormData && window.XMLHttpRequest) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var go = document.getElementById('go'), err = document.getElementById('formerror');
      var box = document.getElementById('upload'), panel = Panel(box);
      err.classList.add('hidden');
      go.disabled = true; go.textContent = 'Starting...';
      var data = new FormData(form);
      var sending = (files && files.files.length) || (form.zip && form.zip.files.length);
      if (sending) { go.textContent = 'Uploading...'; box.classList.remove('hidden'); box.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
      var t0 = Date.now() / 1000;
      var xhr = new XMLHttpRequest();
      xhr.open('POST', form.action || window.location.href);
      xhr.setRequestHeader('X-Requested-With', 'SiteBook');
      xhr.upload.onprogress = function (ev) {
        if (!ev.lengthComputable) return;
        var mb = function (b) { return (b / 1048576).toFixed(1); };
        panel.update(100 * ev.loaded / ev.total, Date.now() / 1000 - t0,
                     mb(ev.loaded) + ' of ' + mb(ev.total) + ' MB sent');
      };
      xhr.upload.onload = function () {
        if (sending) panel.update(100, Date.now() / 1000 - t0, 'Sent - unpacking and checking the files...');
      };
      xhr.onload = function () {
        var res = {};
        try { res = JSON.parse(xhr.responseText); } catch (x) { /* not JSON: an error page */ }
        if (xhr.status === 200 && res.url) { window.location.href = res.url; return; }
        panel.stop(); box.classList.add('hidden');
        err.textContent = res.error || (xhr.status === 413 ? 'That upload is too big (1 GB limit). Use the path on this Mac instead.'
                                                       : 'The upload failed (' + xhr.status + '). Reload the page and try again.');
        err.classList.remove('hidden');
        go.disabled = false; go.textContent = 'Build the site book';
      };
      xhr.onerror = function () {
        panel.stop(); box.classList.add('hidden');
        err.textContent = 'Lost contact with the app - is it still running in the Terminal?';
        err.classList.remove('hidden');
        go.disabled = false; go.textContent = 'Build the site book';
      };
      xhr.send(data);
    });
  }

  // ---- build progress
  var prog = document.getElementById('progress');
  if (prog) {
    var panel = Panel(prog), fill0 = prog.querySelector('.fill');
    fill0.style.width = (fill0.dataset.pct || 0) + '%';
    var tick = function () {
      fetch(prog.dataset.status, { credentials: 'same-origin' })
        .then(function (r) { return r.json(); })
        .then(function (s) {
          if (s.state === 'review') { window.location.reload(); return; }
          if (s.state === 'done' || s.state === 'failed') {
            panel.update(100, s.elapsed || 0, s.state === 'done' ? 'Done' : 'Stopped');
            setTimeout(function () { window.location.reload(); }, 300);
            return;
          }
          panel.update(s.pct || 0, s.elapsed || 0, s.step || '', s.eta);
          setTimeout(tick, 500);
        })
        .catch(function () { setTimeout(tick, 2000); });
    };
    tick();
  }

  // sheet preview
  var prev = document.getElementById('preview');
  if (!prev) return;
  var table = document.getElementById('sheet'), filter = document.getElementById('filter');
  var shown = document.getElementById('shown'), note = document.getElementById('sheetnote');
  var current = null;
  var STATUS = { 'ok': 'ok', 'not supported': 'na', 'feature off': 'na', 'skipped': 'na', 'empty': 'warn', 'FAILED': 'bad', 'MISSING': 'bad', 'Reachable': 'ok', 'No reply': 'bad' };

  function render() {
    if (!current) return;
    var q = (filter.value || '').toLowerCase().trim();
    var rows = current.rows;
    if (q) rows = rows.filter(function (r) { return r.join('\u0001').toLowerCase().indexOf(q) >= 0; });
    var h = '<thead><tr>' + current.columns.map(function (c, i) { return '<th>' + esc(String(c === '' ? colName(i) : c)) + '</th>'; }).join('') + '</tr></thead><tbody>';
    var max = Math.min(rows.length, 500);
    for (var i = 0; i < max; i++) {
      h += '<tr>' + rows[i].map(function (v) {
        var s = v === null || v === undefined ? '' : String(v);
        var cls = STATUS[s] ? ' class="st ' + STATUS[s] + '"' : (typeof v === 'number' ? ' class="num"' : '');
        return '<td' + cls + '>' + esc(s) + '</td>';
      }).join('') + '</tr>';
    }
    table.innerHTML = h + '</tbody>';
    var more = current.total > current.rows.length ? ' (preview of ' + current.rows.length + ' of ' + current.total + ' - all rows are in the workbook)' : '';
    shown.textContent = (q ? rows.length + ' matching' : current.total + ' rows') + more;
  }
  function colName(i) {
    var n = '';
    i += 1;
    while (i > 0) { var m = (i - 1) % 26; n = String.fromCharCode(65 + m) + n; i = Math.floor((i - 1) / 26); }
    return n;
  }
  function esc(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }
  function load(name) {
    prev.querySelectorAll('.tab').forEach(function (t) { t.classList.toggle('on', t.dataset.sheet === name); });
    fetch(prev.dataset.base.replace('__N__', encodeURIComponent(name)), { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (d) { current = d; note.textContent = d.note || ''; render(); });
  }
  prev.querySelectorAll('.tab').forEach(function (t) {
    t.addEventListener('click', function () { load(t.dataset.sheet); });
  });
  document.querySelectorAll('.sheetlink').forEach(function (a) {
    a.addEventListener('click', function (e) {
      e.preventDefault(); load(a.dataset.sheet); prev.scrollIntoView({ behavior: 'smooth' });
    });
  });
  filter.addEventListener('input', render);
  load(prev.querySelector('.tab[data-sheet="Devices and Serials"]') ? 'Devices and Serials' : prev.querySelector('.tab').dataset.sheet);
})();
