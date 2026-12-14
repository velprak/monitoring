(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var me = null, timers = {}, state = { tab: 'containers', levels: {}, trace: '', lines: [], maxId: 0, oldest: null };

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function api(path, opts) {
    return fetch('api/' + path, Object.assign({ credentials: 'same-origin' }, opts || {})).then(function (r) {
      if (r.status === 401 && path !== 'login') { showLogin(); throw new Error('signed out'); }
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || 'Request failed'); return j; });
    });
  }
  function qs(obj) {
    return Object.keys(obj).filter(function (k) { return obj[k] !== '' && obj[k] != null; })
      .map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(obj[k]); }).join('&');
  }
  function fmtTime(ts) {
    var d = new Date(ts * 1000), p = function (n, w) { return String(n).padStart(w || 2, '0'); };
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds()) + '.' + p(d.getMilliseconds(), 3);
  }
  function ago(ts) {
    if (!ts) return '-';
    var s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 90) return Math.round(s) + ' s';
    if (s < 5400) return Math.round(s / 60) + ' min';
    if (s < 129600) return Math.round(s / 3600) + ' h';
    return Math.round(s / 86400) + ' d';
  }
  function bytes(n) {
    if (n == null) return '-';
    if (n >= 1073741824) return (n / 1073741824).toFixed(1) + ' GB';
    return Math.round(n / 1048576) + ' MB';
  }

  /* ---------------- login ---------------- */
  function showLogin() {
    Object.keys(timers).forEach(function (k) { clearInterval(timers[k]); });
    $('app').hidden = true; $('login').hidden = false; $('login-user').focus();
  }
  $('login-form').addEventListener('submit', function (ev) {
    ev.preventDefault();
    $('login-error').textContent = '';
    api('login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: $('login-user').value, password: $('login-pass').value }) })
      .then(function () { $('login-pass').value = ''; run(); })
      .catch(function (e) { $('login-error').textContent = e.message; });
  });
  /* sign-in page: show/hide password, remember the username on this browser, password note */
  $('login-eye').addEventListener('click', function () {
    var show = $('login-pass').type === 'password';
    $('login-pass').type = show ? 'text' : 'password';
    this.setAttribute('aria-pressed', show ? 'true' : 'false'); this.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
  });
  $('login-forgot').addEventListener('click', function () { $('login-forgot-note').hidden = !$('login-forgot-note').hidden; });
  try { var saved = localStorage.getItem('insights.user'); if (saved) { $('login-user').value = saved; $('login-remember').checked = true; } } catch (e) {}
  $('login-form').addEventListener('submit', function () {
    try {
      if ($('login-remember').checked) localStorage.setItem('insights.user', $('login-user').value.trim());
      else localStorage.removeItem('insights.user');
    } catch (e) {}
  });
  $('logout').addEventListener('click', function () {
    api('logout', { method: 'POST' }).then(showLogin, showLogin);
  });

  /* ---------------- tabs ---------------- */
  function showTab(name) {
    state.tab = name;
    ['containers', 'logs', 'images', 'tenants'].forEach(function (t) { $('tab-' + t).hidden = t !== name; });
    Array.prototype.forEach.call($('tabs').children, function (b) { b.classList.toggle('active', b.dataset.tab === name); });
    if (name === 'containers') loadServices();
    if (name === 'logs') loadLogs();
    if (name === 'tenants') loadTenants();
    if (name === 'images') loadImages();
  }
  $('tabs').addEventListener('click', function (ev) { if (ev.target.dataset.tab) showTab(ev.target.dataset.tab); });

  /* ---------------- containers ---------------- */
  var LABEL = { up: 'Up', starting: 'Starting', degraded: 'Degraded', down: 'Down', missing: 'Not found' };
  var SVG = 'http://www.w3.org/2000/svg', ARC = Math.PI * 40;
  function mib(n) { return n == null ? '-' : n >= 1073741824 ? (n / 1073741824).toFixed(1) + ' GiB' : Math.round(n / 1048576) + ' MiB'; }
  function gib(n) { return n ? (n / 1073741824).toFixed(n >= 107374182400 ? 0 : 1) + ' GiB' : ''; }
  function duration(sec) {
    if (sec == null) return '-';
    if (sec < 5400) return Math.max(1, Math.round(sec / 60)) + ' min';
    if (sec < 172800) return (sec / 3600).toFixed(1) + ' h';
    if (sec < 1209600) return (sec / 86400).toFixed(1) + ' days';
    return Math.round(sec / 604800) + ' weeks';
  }
  function tile(label, value, small, attention) {
    var box = el('div', 'tile' + (attention ? ' attention' : '')), b = el('b', '', value);
    if (small) b.append(el('small', '', small));
    box.append(el('span', '', label), b);
    return box;
  }
  function gauge(label, value, hint) {
    var level = value >= 90 ? 'critical' : value >= 75 ? 'high' : 'ok';
    var word = level === 'critical' ? 'Critical' : level === 'high' ? 'High' : 'OK';
    var box = el('div', 'tile gauge ' + level); box.title = hint || '';
    var svg = document.createElementNS(SVG, 'svg'); svg.setAttribute('viewBox', '0 0 100 58'); svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', label + ' ' + value + ' %, ' + word);
    ['track', 'fill'].forEach(function (cls) {
      var p = document.createElementNS(SVG, 'path'); p.setAttribute('class', cls); p.setAttribute('d', 'M10 50 A40 40 0 0 1 90 50');
      if (cls === 'fill') p.setAttribute('stroke-dasharray', (Math.max(0, Math.min(100, value)) / 100 * ARC) + ' ' + ARC);
      svg.append(p);
    });
    var text = document.createElementNS(SVG, 'text'); text.setAttribute('x', '50'); text.setAttribute('y', '47'); text.setAttribute('text-anchor', 'middle');
    text.textContent = (Math.round(value * 10) / 10) + '%'; svg.append(text);
    box.append(el('span', '', label), svg, el('em', '', word));
    return box;
  }
  function usageRow(name, middle, value) {
    var row = el('div', 'usage-row'), n = el('span', 'name', name); n.title = name;
    row.append(n, middle, el('span', 'value', value));
    return row;
  }
  function loadServices() {
    api('containers').then(function (d) {
      $('docker-error').hidden = !d.error; $('docker-error').textContent = d.error || '';
      var list = d.containers, host = d.summary.host || {};

      var svcSel = $('f-service'), keep = svcSel.value;
      svcSel.replaceChildren(new Option('All services', ''));
      list.forEach(function (c) { svcSel.append(new Option(c.name, c.name)); });
      svcSel.value = keep;

      var tiles = $('c-tiles'); tiles.replaceChildren();
      tiles.append(tile('Containers running', d.summary.running, ' / ' + d.summary.total));
      tiles.append(tile('Restarts (24 h)', d.summary.restarts_24h, '', d.summary.restarts_24h > 0));
      if (host.uptime != null) tiles.append(tile('Server uptime', duration(host.uptime)));
      if (host.load1 != null) tiles.append(tile('Load (1 min)', host.load1.toFixed(2)));
      if (host.nodes != null) tiles.append(tile('Nodes ready', host.nodes_ready, ' / ' + host.nodes, host.nodes_ready !== host.nodes));
      [['CPU', host.cpu, host.cores ? host.cores + ' cores' : ''], ['Memory', host.mem, gib(host.mem_total)],
       ['Disk', host.disk, gib(host.disk_total)], ['Swap', host.swap, '']].forEach(function (g) {
        if (g[1] != null) tiles.append(gauge(g[0], g[1], g[2]));
      });

      var cpuMax = 0.1, memMax = 1;
      list.forEach(function (c) { cpuMax = Math.max(cpuMax, c.cpu_percent || 0); memMax = Math.max(memMax, c.mem_bytes || 0); });
      var cpu = $('c-cpu'); cpu.replaceChildren();
      list.filter(function (c) { return c.cpu_percent != null; }).sort(function (a, b) { return b.cpu_percent - a.cpu_percent; }).forEach(function (c) {
        var bar = el('span', 'bar'), fill = el('i'); fill.style.width = Math.max(1, c.cpu_percent / cpuMax * 100) + '%';
        bar.title = c.name + ' · ' + c.cpu_percent.toFixed(1) + ' % of one core'; bar.append(fill);
        cpu.append(usageRow(c.name, bar, c.cpu_percent.toFixed(1) + ' %'));
      });
      if (!cpu.children.length) cpu.append(el('p', 'muted', 'No usage readings yet.'));

      var mem = $('c-mem'); mem.replaceChildren();
      list.filter(function (c) { return c.mem_bytes != null; }).sort(function (a, b) { return b.mem_bytes - a.mem_bytes; }).forEach(function (c) {
        var bar = el('span', 'bar'), fill = el('i'); fill.style.width = Math.max(1, c.mem_bytes / memMax * 100) + '%';
        bar.title = c.name + ' · ' + mib(c.mem_bytes); bar.append(fill);
        mem.append(usageRow(c.name, bar, mib(c.mem_bytes)));
      });
      if (!mem.children.length) mem.append(el('p', 'muted', 'No usage readings yet.'));

      var order = { down: 0, missing: 0, degraded: 1, starting: 2, up: 3 }, body = $('c-status'); body.replaceChildren();
      list.slice().sort(function (a, b) { return (order[a.status] - order[b.status]) || a.name.localeCompare(b.name); }).forEach(function (c) {
        var tr = el('tr'), name = el('td', '', c.name), running = c.status !== 'down' && c.status !== 'missing';
        if (c.replicas != null) name.append(el('small', 'muted', ' ' + c.replicas_ready + '/' + c.replicas));
        var st = el('td'); st.append(el('span', 'pill ' + c.status, LABEL[c.status] || c.status));
        var act = el('td', 'num'), btn = el('button', 'link', 'View logs');
        btn.addEventListener('click', function () { $('f-service').value = c.name; showTab('logs'); });
        act.append(btn);
        tr.append(name, st, el('td', 'num', running && c.started ? duration(Date.now() / 1000 - c.started) : '-'),
          el('td', 'num' + (c.restarts_24h > 0 ? ' err' : ''), c.restarts_24h), act);
        body.append(tr);
      });
      $('services-updated').textContent = 'Updated ' + ago(d.updated) + ' ago · refreshes every 30 seconds';
    }).catch(function () {});
  }
  $('c-refresh').addEventListener('click', loadServices);

  /* ---------------- logs ---------------- */
  function filters() {
    var levels = Object.keys(state.levels).filter(function (k) { return state.levels[k]; }).join(',');
    return { tenant: $('f-tenant').value, service: $('f-service').value, from: $('f-range').value,
      level: levels, q: $('f-q').value.trim(), trace: state.trace };
  }
  function renderRow(l) {
    var row = el('div', 'row ' + l.level);
    var tenant = el('span', 'tenant'); if (l.tenant) tenant.append(el('b', '', l.tenant)); else tenant.textContent = '-';
    row.append(el('span', 't', fmtTime(l.ts)), tenant, el('span', 'svc', l.service), el('span', 'lv', l.level), el('span', 'm', l.msg));
    if (l.trace) {
      var tr = el('span', 'trace', 'request ' + l.trace + ' · ');
      var link = el('button', 'link', 'show this request across services');
      link.addEventListener('click', function (ev) { ev.stopPropagation(); state.trace = l.trace; $('f-service').value = ''; loadLogs(); });
      tr.append(link); row.append(tr);
    }
    row.addEventListener('click', function () { if (!String(window.getSelection())) row.classList.toggle('open'); });
    return row;
  }
  function loadLogs() {
    var f = filters();
    var pill = $('trace-pill'); pill.hidden = !state.trace; pill.replaceChildren();
    if (state.trace) {
      var clear = el('button', 'link', 'clear');
      clear.addEventListener('click', function () { state.trace = ''; loadLogs(); });
      pill.append(el('span', '', 'Showing one request, id ' + state.trace + ' '), clear);
    }
    state.gen = (state.gen || 0) + 1; state.loading = false; state.done = true;
    $('log-table').classList.toggle('one-service', !!f.service);        // the Service filter already says which one
    api('logs?' + qs(Object.assign({ limit: PAGE }, f))).then(function (d) {
      var table = $('log-table'); table.replaceChildren();
      state.maxId = d.max_id; state.lines = d.lines;
      if (!d.lines.length) table.append(el('div', 'empty', 'No log lines match these filters.'));
      d.lines.forEach(function (l) { table.append(renderRow(l)); });
      state.oldest = d.lines.length ? d.lines[d.lines.length - 1] : null;
      state.total = d.total || d.lines.length; state.shown = d.lines.length;
      state.done = d.lines.length < d.limit;
      $('log-scroll').scrollTop = 0;
      status(); setTimeout(fillScreen, 50);
    }).catch(function () {});
    loadOverview();
    api('histogram?' + qs(f)).then(function (d) {
      var h = $('histogram'); h.replaceChildren();
      var max = Math.max.apply(null, d.buckets.map(function (b) { return b.error + b.warn + b.other; }).concat([1]));
      d.buckets.forEach(function (b) {
        var bar = el('div', 'bar');
        bar.title = new Date(b.t * 1000).toLocaleString() + ': ' + (b.error + b.warn + b.other) + ' lines, ' + b.error + ' errors';
        [['other', ''], ['warn', 'w'], ['error', 'e']].forEach(function (p) {
          if (b[p[0]]) { var seg = el('i', p[1]); seg.style.height = Math.max(2, b[p[0]] / max * 100) + '%'; bar.append(seg); }
        });
        h.append(bar);
      });
    }).catch(function () {});
  }
  /* Panels above the stream: rates, errors per service, latest errors. */
  function loadOverview() {
    if (state.tab !== 'logs') return;
    var gen = state.gen, f = filters();
    api('overview?' + qs(f)).then(function (d) {
      if (gen !== state.gen) return;
      $('o-lines').textContent = d.per_minute.lines; $('o-errors').textContent = d.per_minute.errors; $('o-warnings').textContent = d.per_minute.warnings;
      $('o-errors-box').classList.toggle('bad', d.per_minute.errors > 0);
      $('o-warnings-box').classList.toggle('warn', d.per_minute.warnings > 0);
      $('o-total').textContent = d.errors_total ? '· ' + d.errors_total.toLocaleString() + ' in this period' : '';
      var box = $('o-services'); box.replaceChildren();
      var max = Math.max.apply(null, d.errors_by_service.map(function (s) { return s.errors; }).concat([1]));
      d.errors_by_service.forEach(function (s) {
        var row = el('button', 'usage-row svc-row'), bar = el('span', 'bar err'), fill = el('i');
        fill.style.width = Math.max(1, s.errors / max * 100) + '%'; bar.append(fill);
        var name = el('span', 'name', s.service); name.title = s.service;
        row.title = 'Show the errors of ' + s.service;
        row.append(name, bar, el('span', 'value', s.errors.toLocaleString()));
        row.addEventListener('click', function () {
          $('f-service').value = s.service;
          Array.prototype.forEach.call($('f-levels').children, function (b) {
            var on = b.dataset.level === 'ERROR,FATAL'; b.classList.toggle('on', on);
            b.dataset.level.split(',').forEach(function (l) { state.levels[l] = on; });
          });
          loadLogs();
        });
        box.append(row);
      });
      if (!d.errors_by_service.length) box.append(el('p', 'muted none', 'No errors in this period.'));
      var recent = $('o-recent'); recent.replaceChildren();
      d.recent_errors.forEach(function (l) { recent.append(renderRow(l)); });
      if (!d.recent_errors.length) recent.append(el('p', 'muted none', 'No errors in this period.'));
    }).catch(function () {});
  }

  function tail() {
    if (state.tab !== 'logs' || !$('f-live').checked) return;
    api('logs?' + qs(Object.assign({ limit: 500, after: state.maxId }, filters(), { from: '5m' }))).then(function (d) {
      state.maxId = Math.max(state.maxId, d.max_id);
      var table = $('log-table');
      if (d.lines.length && table.firstChild && table.firstChild.classList.contains('empty')) table.replaceChildren();
      d.lines.forEach(function (l) { table.prepend(renderRow(l)); });
      state.shown += d.lines.length; state.total += d.lines.length; status();
    }).catch(function () {});
  }
  /* Older lines load by themselves as the reader nears the end, until the whole period is shown. */
  var PAGE = 500;
  function status() {
    $('log-count').textContent = state.total ? 'Showing ' + state.shown.toLocaleString() + ' of ' + state.total.toLocaleString() + ' lines, newest first' : '';
    $('log-end').textContent = !state.total ? '' : state.done ? 'End of logs for this period.' : 'Loading older lines…';
  }
  function loadOlder() {
    if (state.loading || state.done || !state.oldest || state.tab !== 'logs') return;
    state.loading = true;
    var gen = state.gen;
    api('logs?' + qs(Object.assign({ limit: PAGE, before_ts: state.oldest.ts, before_id: state.oldest.id }, filters()))).then(function (d) {
      if (gen !== state.gen) return;                       // filters changed while this page was loading
      var frag = document.createDocumentFragment();
      d.lines.forEach(function (l) { frag.append(renderRow(l)); });
      $('log-table').append(frag);
      if (d.lines.length) state.oldest = d.lines[d.lines.length - 1];
      state.shown += d.lines.length; state.total = Math.max(state.total, state.shown);
      state.done = d.lines.length < d.limit;
      state.loading = false; status(); setTimeout(fillScreen, 50);
    }).catch(function () { state.loading = false; });
  }
  function fillScreen() {                                  // the marker is near the bottom edge of the log box
    if ($('log-end').getBoundingClientRect().top < $('log-scroll').getBoundingClientRect().bottom + 800) loadOlder();
  }
  $('log-scroll').addEventListener('scroll', fillScreen, { passive: true });
  window.addEventListener('resize', fillScreen);
  ['f-tenant', 'f-service', 'f-range'].forEach(function (id) { $(id).addEventListener('change', loadLogs); });
  var typing; $('f-q').addEventListener('input', function () { clearTimeout(typing); typing = setTimeout(loadLogs, 350); });
  $('f-levels').addEventListener('click', function (ev) {
    var b = ev.target.closest('.chip'); if (!b) return;
    b.classList.toggle('on');
    b.dataset.level.split(',').forEach(function (l) { state.levels[l] = b.classList.contains('on'); });
    loadLogs();
  });
  $('f-download').addEventListener('click', function () {
    window.location = 'api/logs?' + qs(Object.assign({ limit: 200000, format: 'text' }, filters()));
  });

  /* three-dots menus: view a box full screen (Log stream, Container status) */
  var fullBoxes = [];
  function dotsMenu(btn, menu, box, fullBtn, focusEl, onChange) {
    function open(o) { $(menu).hidden = !o; $(btn).setAttribute('aria-expanded', o ? 'true' : 'false'); }
    function full(on) {
      $(box).classList.toggle('full', on);
      document.body.classList.toggle('no-scroll', on);
      $(fullBtn).textContent = on ? 'Exit full screen' : 'View full screen';
      if (onChange) onChange();
      $(focusEl).focus();
    }
    $(btn).addEventListener('click', function (e) {
      e.stopPropagation(); var o = $(menu).hidden;
      fullBoxes.forEach(function (f) { f.open(false); }); open(o);
    });
    $(fullBtn).addEventListener('click', function () { open(false); full(!$(box).classList.contains('full')); });
    var f = { open: open, full: full, isOpen: function () { return !$(menu).hidden; }, isFull: function () { return $(box).classList.contains('full'); } };
    fullBoxes.push(f); return f;
  }
  var logBox = dotsMenu('log-menu-btn', 'log-menu', 'log-stream', 'log-full', 'log-scroll', function () { fillScreen(); });
  dotsMenu('cs-menu-btn', 'cs-menu', 'cs-panel', 'cs-full', 'cs-wrap');
  $('log-menu-download').addEventListener('click', function () { logBox.open(false); $('f-download').click(); });
  document.addEventListener('click', function () { fullBoxes.forEach(function (f) { f.open(false); }); });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    var menus = fullBoxes.filter(function (f) { return f.isOpen(); });
    if (menus.length) menus.forEach(function (f) { f.open(false); });
    else fullBoxes.forEach(function (f) { if (f.isFull()) f.full(false); });
  });

  /* ---------------- images ---------------- */
  var images = [];
  function renderImages() {
    var q = $('i-q').value.trim().toLowerCase(), usedOnly = $('i-used').checked, body = $('i-rows'); body.replaceChildren();
    var list = images.filter(function (r) {
      if (usedOnly && !r.used_by.length) return false;
      return !q || (r.repository + ':' + r.tag + ' ' + r.digest + ' ' + r.id + ' ' + r.used_by.join(' ')).toLowerCase().indexOf(q) >= 0;
    });
    list.forEach(function (r) {
      var tr = el('tr'), digest = el('td', 'mono digest', r.digest || '-');
      if (!r.digest) digest.title = 'No registry digest: the image was built or loaded locally and never pushed or pulled.';
      var used = el('td');
      if (r.used_by.length) r.used_by.forEach(function (n) { used.append(el('span', 'pill up', n), ' '); }); else used.append(el('span', 'muted', 'not in use'));
      tr.append(el('td', 'repo', r.repository), el('td', 'mono', r.tag), digest, el('td', 'mono', r.id || '-'),
        el('td', 'num', r.size != null ? mib(r.size) : '-'),
        el('td', '', r.created ? new Date(r.created * 1000).toLocaleDateString() + ' (' + ago(r.created) + ' ago)' : '-'), used);
      body.append(tr);
    });
    if (!list.length) { var tr = el('tr'), td = el('td', 'muted', images.length ? 'No image matches this filter.' : 'No images found.'); td.colSpan = 7; tr.append(td); body.append(tr); }
    $('i-count').textContent = 'Showing ' + list.length + ' of ' + images.length + ' images';
  }
  function loadImages() {
    api('images').then(function (d) {
      images = d.images; $('i-error').hidden = true;
      if (d.platform === 'kubernetes') $('i-intro').textContent = 'Every image the pods in this namespace run, with its tag and digest, and the workloads using it.';
      renderImages();
    }).catch(function (e) { $('i-error').hidden = false; $('i-error').textContent = 'Could not read the images: ' + e.message; });
  }
  $('i-q').addEventListener('input', renderImages);
  $('i-used').addEventListener('change', renderImages);
  $('i-refresh').addEventListener('click', loadImages);

  /* ---------------- tenants ---------------- */
  function loadTenants() {
    api('tenants?from=24h').then(function (d) {
      var sel = $('f-tenant'), keep = sel.value;
      sel.replaceChildren();
      if (me.role === 'admin') { sel.append(new Option('All tenants', ''), new Option('No tenant (platform)', '-')); }
      var body = $('tenant-rows'); body.replaceChildren();
      d.tenants.forEach(function (t) {
        if (t.tenant) sel.append(new Option(t.tenant, t.tenant));
        var tr = el('tr');
        var top = Object.keys(t.services).sort(function (a, b) { return t.services[b].lines - t.services[a].lines; }).slice(0, 3).join(', ');
        tr.append(el('td', '', t.tenant || 'No tenant (platform lines)'), el('td', 'num', t.lines.toLocaleString()),
          el('td', 'num' + (t.errors ? ' err' : ''), t.errors.toLocaleString()), el('td', 'num', t.warnings.toLocaleString()),
          el('td', '', t.last ? ago(t.last) + ' ago' : 'no lines'), el('td', 'muted', top || '-'));
        tr.addEventListener('click', function () { $('f-tenant').value = t.tenant || '-'; $('f-range').value = '24h'; showTab('logs'); });
        body.append(tr);
      });
      if (me.role === 'tenant' && !sel.options.length) sel.append(new Option(me.tenant, me.tenant));
      if (Array.prototype.some.call(sel.options, function (o) { return o.value === keep; })) sel.value = keep;
    }).catch(function () {});
  }

  /* ---------------- start ---------------- */
  /* Inside the portal: sign in with the portal user's own Keycloak token (no Insights login). */
  function portalToken() {
    try { return window.parent !== window && window.parent.__insightsToken ? window.parent.__insightsToken() : ''; }
    catch (e) { return ''; }
  }
  var embedded = false;
  try { embedded = window.parent !== window && typeof window.parent.__insightsToken === 'function'; } catch (e) {}
  if (embedded) document.documentElement.classList.add('embedded');

  function sso(attempt) {
    var token = portalToken();
    if (!token) {
      if (attempt < 20) return setTimeout(function () { sso(attempt + 1); }, 300);
      $('login-error').textContent = 'Could not read your portal session. Open any portal page once, then open Insights again.';
      return showLogin();
    }
    fetch('api/sso', { method: 'POST', credentials: 'same-origin', headers: { Authorization: 'Bearer ' + token } })
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || 'Sign-in failed'); }); })
      .then(run)
      .catch(function (e) { $('login-error').textContent = e.message; showLogin(); });
  }
  function start() { if (embedded) sso(0); else run(); }

  function run() {
    api('me').then(function (m) {
      me = m;
      $('logout').hidden = !!m.sso;
      document.querySelector('[data-tab=tenants]').hidden = m.role !== 'admin';
      $('f-tenant-wrap').hidden = m.role !== 'admin';
      document.documentElement.classList.toggle('tenant-view', m.role !== 'admin');
      document.documentElement.classList.remove('embedded');
      $('login').hidden = true; $('app').hidden = false;
      $('who').textContent = m.role === 'tenant' ? 'Tenant: ' + m.tenant : m.user + ' · all tenants';
      Object.keys(timers).forEach(function (k) { clearInterval(timers[k]); });
      loadTenants(); loadServices();                 // also fills the Service filter on the Logs tab
      showTab(m.role === 'tenant' ? 'logs' : 'containers');
      timers.services = setInterval(function () { if (state.tab === 'containers') loadServices(); }, 30000);
      timers.tail = setInterval(tail, 3000);
      timers.overview = setInterval(loadOverview, 30000);
      timers.tenants = setInterval(function () { if (state.tab === 'tenants') loadTenants(); }, 30000);
    }).catch(function () {});
  }
  start();
})();
