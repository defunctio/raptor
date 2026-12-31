'use strict';

(() => {
  const byId = id => document.getElementById(id);
  const set = (id, value) => { byId(id).textContent = value; };
  const phases = {
    admission: 'Admission', queued: 'Queued', booting: 'Booting', transfer: 'Transfer',
    running: 'Running', cleanup: 'Cleanup', settling: 'Settling', stopped: 'Stopped'
  };
  const durations = Object.keys(phases).filter(key => key !== 'stopped');
  const outcomes = {
    completed: 'Completed', nonzero: 'Nonzero exit', timeout: 'Timed out',
    cancelled: 'Cancelled', budget_stop: 'Budget stopped', setup_error: 'Setup failed',
    execution_error: 'Execution failed', failed: 'Failed'
  };
  const states = {
    settled: 'Settled', standalone: 'Standalone', unavailable: 'Unavailable',
    not_started: 'Not started', pending: 'Pending', unpriced: 'Unpriced'
  };
  const cleanups = {not_started: 'No guest recorded', unconfirmed: 'Cleanup unconfirmed', reaped: 'Guest reaped'};
  const key = location.hash.slice(1);
  history.replaceState(null, '', '/');
  const filters = document.querySelectorAll('[data-filter]');
  const list = byId('list');
  const rows = new Map();
  const bars = new Map();
  const narrow = matchMedia('(max-width: 970px)');
  let filter = 'all';
  let selected = null;
  let frame = null;
  let timer = 0;
  let trouble = '';
  let failures = 0;
  let paused = false;
  let inFlight = false;

  function element(tag, className, label = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = label;
    return node;
  }

  function size(bytes) {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let index = 0;
    while (bytes >= 1024 && index < units.length - 1) {
      bytes /= 1024;
      index += 1;
    }
    return Number(bytes.toFixed(bytes >= 100 ? 0 : 1)) + ' ' + units[index];
  }

  function duration(ms) {
    if (ms < 1000) return ms + ' ms';
    if (ms < 60000) return (ms / 1000).toFixed(1) + ' s';
    const sec = Math.floor(ms / 1000);
    if (sec < 3600) return Math.floor(sec / 60) + 'm ' + sec % 60 + 's';
    return Math.floor(sec / 3600) + 'h ' + Math.floor(sec / 60) % 60 + 'm';
  }

  function amount(usd, partial = false) {
    if (usd == null) return '—';
    if (usd > 0 && usd < 0.0001) return partial ? '> $0' : '< $0.0001';
    const places = usd && (partial || usd < 1) ? 4 : 2;
    // Rounding up a lower bound can overstate the actual charge.
    const units = usd * 10000;
    const display = partial ? Math.floor(units + units * Number.EPSILON) / 10000 : usd;
    return (partial ? '≥ ' : '') + '$' + display.toFixed(places);
  }

  function transfer(bytes, ms) {
    return size(bytes) + (ms > 0 && bytes > 0 ? ' · ' + size(1000 * bytes / ms) + '/s' : '');
  }

  const active = job => !job.stale && ['booting', 'transfer', 'running', 'cleanup'].includes(job.phase);
  const queued = job => !job.stale && job.phase === 'queued';
  const partial = job => ['pending', 'unavailable', 'unpriced'].includes(job.settlement);
  const failed = job => job.exit_reason && job.exit_reason !== 'completed';
  const attention = job => job.stale || failed(job) ||
    (job.phase === 'stopped' && (partial(job) || job.cleanup === 'unconfirmed'));
  const price = job => amount(job.usd, partial(job));
  const nickname = job => 'VM ' + job.id.slice(0, 6).toUpperCase();
  const phaseName = job => job.stale ? 'Stale' : job.exit_reason ? outcomes[job.exit_reason] : phases[job.phase];
  const tone = job => job.stale || failed(job) ? 'error' : attention(job) ? 'pending' : job.phase;

  function summary(jobs) {
    const running = jobs.filter(active);
    const sum = (items, key) => items.reduce((total, job) => total + job[key], 0);
    const input = sum(jobs, 'input_bytes'), output = sum(jobs, 'output_bytes');
    const costed = jobs.filter(job => job.usd != null);
    const unknown = jobs.length - costed.length;
    const incomplete = costed.filter(partial).length;
    const unreported = frame.state !== 'ok' || frame.skipped > 0;
    const measured = jobs.length > 0 || !unreported;
    set('active', measured ? running.length : '—');
    set('queue-count', measured ? jobs.filter(queued).length + ' queued · ' +
      jobs.filter(job => job.phase === 'stopped').length + ' stopped' : 'No measurements');
    set('cpus', measured ? sum(running, 'vcpus') + ' vCPU' : '—');
    set('memory', measured ? size(sum(running, 'guest_mib') * 1048576) + ' guest RAM' : 'No measurements');
    set('bytes', measured ? size(input + output) : '—');
    set('breakdown', measured ? size(input) + ' in · ' + size(output) + ' out' : 'No measurements');
    set('total', costed.length ? amount(sum(costed, 'usd'), !!(incomplete || unknown || unreported)) : '—');
    const note = [];
    if (incomplete) note.push(incomplete + ' incomplete');
    if (unknown) note.push(unknown + ' unmetered');
    set('accounting', note.join(' · ') || (costed.length ? 'Reported costs settled' : 'No costs reported'));
  }

  for (const phase of durations) {
    const item = element('li', '');
    const track = element('span', 'track');
    const fill = element('span', 'fill');
    const metric = element('span', 'duration');
    track.setAttribute('aria-hidden', 'true');
    track.append(fill);
    item.append(element('span', '', phases[phase]), track, metric);
    byId('timeline').append(item);
    bars.set(phase, {item, fill, metric});
  }

  function detail(job) {
    byId('selected').hidden = !job;
    byId('pick').hidden = !!job;
    byId('back').hidden = !job;
    if (!job) return;
    set('guest', nickname(job));
    set('phase', phaseName(job));
    byId('phase').dataset.tone = tone(job);
    const shape = job.vcpus + ' vCPU · ' + size(job.guest_mib * 1048576) + ' RAM';
    const host = job.accelerator === 'unknown' ? 'No accelerator reported' : job.accelerator.toUpperCase();
    set('configuration', host + ' · ' + shape);
    set('elapsed', duration(job.elapsed_ms));
    for (const [phase, bar] of bars) {
      const ms = job.durations_ms[phase];
      const current = job.phase === phase && !job.stale;
      bar.item.classList.toggle('current', current);
      bar.fill.style.width = ms ? Math.max(1, Math.min(100, 100 * ms / Math.max(1, job.elapsed_ms))) + '%' : '0';
      bar.metric.textContent = ms || current ? duration(ms) : '—';
    }
    let outcome;
    if (job.stale) {
      outcome = 'Writer lost during ' + phases[job.phase].toLowerCase() + '. Last observation only. ' + cleanups[job.cleanup] + '.';
    } else if (job.exit_reason) {
      outcome = cleanups[job.cleanup] + ' · ' + new Date(job.updated_ms).toLocaleTimeString();
    } else {
      const age = Math.max(0, frame.now_ms - job.updated_ms);
      outcome = 'Last change ' + (age < 2000 ? 'just now' : duration(age) + ' ago');
      if (job.slot_limit) outcome += ' · Slot limit ' + job.slot_limit;
    }
    set('outcome', outcome);
    byId('outcome').classList.toggle('warn', !!(job.stale || (job.exit_reason && job.cleanup === 'unconfirmed')));
    set('inbound', transfer(job.input_bytes, job.durations_ms.transfer));
    set('outbound', transfer(job.output_bytes, job.durations_ms.running));
    set('requests', job.requests ?? '—');
    set('cost', price(job));
    const awaiting = !job.stale && job.phase !== 'stopped' && job.settlement === 'unavailable';
    set('settlement', awaiting ? 'Awaiting settlement' : states[job.settlement]);
    let note = '';
    if (job.booking_missing) note = 'The local charge record is unavailable. The displayed cost may be incomplete.';
    else if (job.settlement === 'standalone') note = 'No dispatcher measurement for this guest.';
    else if (job.stale && partial(job)) note = 'The job’s final charge is unconfirmed.';
    else if (job.phase !== 'stopped' && !job.stale) note = 'Requests and charges are reported at settlement.';
    else if (partial(job)) note = 'Accounting is incomplete. Any known cost is a lower bound.';
    else if (job.settlement === 'settled') note = 'Includes any later local charge corrections.';
    set('explanation', note);
    byId('explanation').hidden = !note;
    byId('explanation').classList.toggle('warn', job.phase === 'stopped' && partial(job));
  }

  function newRow(id) {
    const li = element('li', '');
    const button = element('button', 'columns row');
    button.type = 'button';
    button.dataset.id = id;
    button.setAttribute('aria-controls', 'detail');
    const label = element('span', 'label'), name = element('span', ''), host = element('small', '');
    label.append(name, host);
    const phase = element('span', 'chip'), elapsed = element('span', 'time');
    const count = element('span', 'requests'), cost = element('span', 'cost');
    button.append(label, phase, elapsed, count, cost);
    li.append(button);
    button.addEventListener('click', () => {
      selected = id;
      render();
      if (narrow.matches) byId('detail').focus();
    });
    return {li, button, name, host, phase, elapsed, count, cost};
  }

  function showRow(row, job) {
    row.button.setAttribute('aria-pressed', String(job.id === selected));
    row.name.textContent = nickname(job);
    row.host.textContent = job.accelerator === 'unknown' ? '—' : job.accelerator.toUpperCase();
    row.phase.textContent = phaseName(job);
    row.phase.dataset.tone = tone(job);
    row.elapsed.textContent = duration(job.elapsed_ms);
    row.count.textContent = job.requests ?? '—';
    row.cost.textContent = price(job);
    row.cost.classList.toggle('attention', partial(job) && job.usd != null);
    row.button.setAttribute('aria-label', [
      nickname(job), phaseName(job), duration(job.elapsed_ms) + ' elapsed',
      job.requests == null ? 'requests unavailable' : job.requests + ' requests',
      job.usd == null ? 'cost unavailable' : 'cost ' + price(job),
    ].join(', '));
  }

  function render() {
    if (!frame) return;
    summary(frame.jobs);
    const matches = {all: () => true, active, queued, stopped: job => job.phase === 'stopped', attention};
    const visible = frame.jobs.filter(matches[filter]);
    const ids = new Set(visible.map(job => job.id));
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.id : null;
    if (!ids.has(selected)) selected = visible[0]?.id ?? null;
    for (const [id,row] of rows) {
      if (!ids.has(id)) {
        row.li.remove();
        rows.delete(id);
      }
    }
    visible.forEach((job, i) => {
      if (!rows.has(job.id)) rows.set(job.id, newRow(job.id));
      const row = rows.get(job.id);
      showRow(row, job);
      if (list.children[i] !== row.li) list.insertBefore(row.li, list.children[i] || null);
    });
    if (focused && document.activeElement.dataset.id !== focused) {
      (rows.get(focused)?.button || rows.get(selected)?.button || byId('jobs')).focus({preventScroll:true});
    }
    byId('legend').hidden = !visible.length;
    byId('empty').hidden = !!visible.length;
    if (!visible.length) {
      const filtered = !!frame.jobs.length;
      const unavailable = frame.state === 'unavailable' || frame.skipped > 0;
      set('empty-title', filtered ? 'No matching guests' : unavailable ? 'Activity unavailable' : 'No activity yet');
      set('empty-description', filtered ? 'Choose another filter to view reported guests.' : unavailable ?
        'Check local metadata permissions and the activity schema.' :
        'Set this variable in the host environment before a delegation to report its activity here.');
      byId('enable').hidden = filtered || unavailable;
    }
    detail(visible.find(job => job.id === selected));
    set('count', visible.length + ' of ' + frame.jobs.length + (frame.jobs.length === 1 ? ' guest' : ' guests'));
    set('updated', 'Updated ' + new Date(frame.now_ms).toLocaleTimeString());
  }

  function status() {
    const stale = frame?.jobs.filter(job => job.stale).length;
    const warnings = [];
    if (trouble) warnings.push(trouble);
    if (frame?.state === 'unavailable') warnings.push('Local telemetry is unavailable. Check the operator’s private directory.');
    if (frame?.state === 'limited') warnings.push('The local history limit was reached. Totals cover only the retained jobs.');
    if (frame?.skipped) warnings.push(frame.skipped + ' invalid or unreadable sample(s) omitted.');
    if (stale) warnings.push(stale + (stale === 1 ? ' guest has' : ' guests have') +
      ' lost contact with the host writer. Last observations are marked stale.');
    if (paused) warnings.push('Updates paused. Measurements reflect the last refresh.');
    byId('notice').hidden = !warnings.length;
    set('notice', warnings.join(' '));
    const empty = !frame?.jobs.length;
    const mode = trouble ? 'lost' : paused || warnings.length ? 'warning' : empty ? 'waiting' : 'live';
    byId('connection').dataset.mode = mode;
    set('connection', trouble ? 'Offline' : paused ? 'Paused' : warnings.length ? 'Check feed' : empty ? 'Waiting' : 'Live');
    byId('pause').classList.toggle('paused', paused);
    set('pause-label', paused ? 'Resume' : 'Pause');
  }

  for (const choice of filters) {
    choice.addEventListener('click', () => {
      filter = choice.dataset.filter;
      for (const button of filters) button.setAttribute('aria-pressed', String(button === choice));
      render();
    });
  }
  list.addEventListener('keydown', event => {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const options = [...list.querySelectorAll('button')];
    const index = options.indexOf(event.target);
    if (index < 0) return;
    event.preventDefault();
    const next = {ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: options.length - 1}[event.key];
    const target = options[Math.max(0, Math.min(options.length - 1, next))];
    selected = target.dataset.id;
    render();
    target.focus();
  });
  byId('back').addEventListener('click', () => (rows.get(selected)?.button || byId('jobs')).focus());

  function authorizedLinkNeeded() {
    clearTimeout(timer);
    trouble = 'Open the private link printed by the current local viewer to connect.';
    if (frame) {
      frame = {state:'missing', jobs:[], now_ms:0};
      render();
      set('updated','');
    }
    frame = null;
    byId('pause').disabled = byId('refresh').disabled = true;
    byId('empty').hidden = false;
    byId('enable').hidden = true;
    set('empty-title', 'Private link required');
    set('empty-description', 'A new viewer session needs a new viewing link.');
    status();
  }

  function valid(data) {
    const count = n => Number.isSafeInteger(n) && n >= 0;
    return data && data.schema === 1 && ['ok','limited','missing','unavailable'].includes(data.state) &&
      count(data.now_ms) && count(data.skipped) && Array.isArray(data.jobs) && data.jobs.length <= 512 &&
      data.jobs.every(job => job && typeof job.id === 'string' && /^[0-9a-f]{16}$/.test(job.id) &&
        Object.hasOwn(phases, job.phase) && Object.hasOwn(states, job.settlement) &&
        Object.hasOwn(cleanups, job.cleanup) && typeof job.stale === 'boolean' &&
        ['tcg','hvf','kvm','unknown'].includes(job.accelerator) &&
        (job.phase === 'stopped' ? Object.hasOwn(outcomes, job.exit_reason) : job.exit_reason === null) &&
        [job.updated_ms, job.elapsed_ms, job.vcpus, job.guest_mib, job.slot_limit, job.input_bytes, job.output_bytes].every(count) &&
        durations.every(name => count(job.durations_ms?.[name])) &&
        (job.requests === null || count(job.requests)) && (job.usd === null || (Number.isFinite(job.usd) && job.usd >= 0)));
  }

  async function refresh(manual = false) {
    if (inFlight || (paused && !manual)) return;
    inFlight = true;
    clearTimeout(timer);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
      const response = await fetch('/v1/activity', {
        headers: {'X-VM-View': key}, credentials: 'omit', cache: 'no-store', redirect: 'error',
        signal: controller.signal, mode: 'same-origin'
      });
      if (response.status === 403) {
        authorizedLinkNeeded();
        return;
      }
      if (!response.ok) throw new Error('activity not available');
      const data = await response.json();
      if (!valid(data)) throw new Error('invalid schema');
      if (paused && !manual) return;
      failures = 0;
      trouble = '';
      frame = data;
      render();
    } catch {
      failures++;
      trouble = 'Connection lost. ' + (frame ? 'Showing the last sample. ' : '') +
        (paused ? 'Refresh to retry.' : 'Reconnecting automatically.');
    } finally {
      clearTimeout(timeout);
      inFlight = false;
      status();
      if (!paused && !byId('refresh').disabled) {
        timer = setTimeout(refresh, Math.min(12000, 1500 * 2 ** Math.min(3, failures)));
      }
    }
  }
  byId('pause').addEventListener('click', () => {
    paused = !paused;
    clearTimeout(timer);
    status();
    if (!paused) refresh();
  });
  byId('refresh').addEventListener('click', () => refresh(true));
  if (/^[a-zA-Z0-9_-]{43}$/.test(key)) {
    byId('pause').disabled = byId('refresh').disabled = false;
    refresh();
  } else {
    authorizedLinkNeeded();
  }
})();
