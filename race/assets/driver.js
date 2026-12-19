function gapToCarAhead(cars, car, ahead) {
  if (!ahead || car === ahead) return null;
  const laps = (Number(ahead.laps) || 0) - (Number(car.laps) || 0);
  if (laps > 0) return laps + (laps === 1 ? ' lap' : ' laps');
  if (Number.isFinite(car.leader) && Number.isFinite(ahead.leader)) return Math.max(0, car.leader - ahead.leader);
  const from = cars.indexOf(ahead);
  const to = cars.indexOf(car);
  if (from < 0 || to <= from) return null;
  const between = cars.slice(from + 1, to + 1);
  if (!between.every(item => Number.isFinite(item.ahead))) return null;
  return between.reduce((sum, item) => sum + item.ahead, 0);
}

function standingsWindow(cars, teamCar, category) {
  const source = Array.isArray(cars) ? cars : [];
  const list = (category ? source.filter(car => car.category === category) : source).slice();
  const index = list.findIndex(car => car.no === teamCar);
  if (index < 0) return {place: null, total: list.length, lines: []};
  const picks = index === 0 ? [0, 1, 2]
    : index === list.length - 1 ? [list.length - 3, list.length - 2, list.length - 1]
    : [index - 1, index, index + 1];
  const lines = picks.filter(item => item >= 0 && item < list.length).map(item => {
    const car = list[item];
    const ahead = item > 0 ? list[item - 1] : null;
    return {
      place: item + 1, no: car.no, team: car.team || '', you: car.no === teamCar,
      gap: ahead ? gapToCarAhead(source, car, ahead) : null,
    };
  });
  return {place: index + 1, total: list.length, lines};
}

// When the race clock was at zero, as a timestamp. Null until something tells.
function raceStart(timing, elapsed, plannedStart, now, previous) {
  const given = Date.parse(timing?.startedAt);
  if (Number.isFinite(given)) return {at: given, live: true, session: timing.session};
  const known = previous?.live && previous.session === timing?.session ? previous : null;
  if (timing?.running && Number.isFinite(elapsed)) {
    const at = now - elapsed * 1000;
    // Passages arrive unevenly: ignore small shifts, so the minutes on screen stay still.
    return known && Math.abs(known.at - at) < 20000 ? known : {at, live: true, session: timing.session};
  }
  if (known) return known;
  const planned = Date.parse(plannedStart);
  return Number.isFinite(planned) ? {at: planned, live: false} : null;
}

/* The team's drivers by best lap: the gap to the fastest, the stint it was set in, and all the laps they completed.
   A lap belongs to the stint it ended in, so driver corrections from the desk count here too.
   Pit laps count as completed but never as a best lap. Drivers without a best lap come last. */
function teamRanking(rows, laps) {
  const drivers = new Map();
  const entry = name => {
    const driver = String(name || '').trim();
    if (!driver) return null;
    if (!drivers.has(driver)) drivers.set(driver, {driver, stint: null, best: null, laps: 0});
    return drivers.get(driver);
  };
  for (const row of rows) entry(row.driver);
  const driven = rows.filter(row => row.state !== 'upcoming');
  for (const lap of laps || []) {
    const stint = Number.isFinite(lap.time) ? driven.filter(row => row.start < lap.time).pop() : null;
    const item = entry(stint ? stint.driver : lap.driver);
    if (!item) continue;
    item.laps += 1;
    if (lap.condition === 'Pit lap' || !Number.isFinite(lap.seconds)) continue;
    if (item.best == null || lap.seconds < item.best) {
      item.best = lap.seconds;
      item.stint = stint ? stint.driverStintNumber ?? stint.number : null;
    }
  }
  const ranking = [...drivers.values()].sort((a, b) => (a.best ?? Infinity) - (b.best ?? Infinity) || 0);
  return ranking.map((item, index) => ({
    ...item, place: item.best == null ? null : index + 1,
    gap: item.best == null || !index ? null : item.best - ranking[0].best,
  }));
}

const t3DriverArea = {gapToCarAhead, standingsWindow, raceStart, teamRanking};
if (typeof module !== 'undefined' && module.exports) module.exports = t3DriverArea;
if (typeof window !== 'undefined') window.t3DriverArea = t3DriverArea;

if (typeof window !== 'undefined' && window.t3Driver && window.t3Proposal) {
  const boot = window.t3Driver;
  const proposal = window.t3Proposal;
  const sections = new Map(Object.entries(boot.sections || {}));
  let timing = null;
  let timingAt = 0;
  let liveTiming = boot.source !== 'sample';
  let race = {live: false, proposed: false, rows: []};
  let start = null;
  let view = 'mine';
  let shownStints = '';
  let shownLimits = '';

  const $ = id => document.getElementById(id);
  const text = (id, value) => { const node = $(id); if (node) node.textContent = value; };

  function sameName(left, right) {
    return String(left || '').trim() === String(right || '').trim();
  }
  function clock(seconds) {
    if (!Number.isFinite(seconds)) return '—';
    const sign = seconds < 0 ? '−' : '';
    const total = Math.max(0, Math.floor(Math.abs(seconds)));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor(total % 3600 / 60);
    const secs = total % 60;
    return sign + [hours, minutes, secs].map(part => String(part).padStart(2, '0')).join(':');
  }
  function hoursUntil(seconds) {
    if (!Number.isFinite(seconds)) return '—';
    const total = Math.max(0, Math.round(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor(total % 3600 / 60);
    if (hours && minutes) return hours + ' h ' + minutes + ' min';
    if (hours) return hours + ' h';
    return minutes + ' min';
  }
  function lapLabel(seconds) {
    const minutes = Math.floor(seconds / 60);
    const remain = (seconds - minutes * 60).toFixed(3).padStart(6, '0');
    return minutes + ':' + remain;
  }
  function gapLabel(gap) {
    if (gap == null || gap === '') return '—';
    return typeof gap === 'number' ? gap.toFixed(1) + 's' : String(gap);
  }
  function dayTime(seconds) {
    if (!start || !Number.isFinite(seconds)) return '';
    const date = new Date(start.at + seconds * 1000);
    return date.toLocaleDateString('en-GB', {weekday: 'short'}) + ' ' +
      date.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit'});
  }
  function pill(label, kind) {
    const node = document.createElement('span');
    node.className = 'pill';
    node.dataset.kind = kind;
    node.textContent = label;
    return node;
  }
  function stopPills(stop) {
    if (!stop) return [pill('Finish', 'finish')];
    const label = {long: 'Long stop', short: 'Short stop', penalty: 'Stop and go'}[stop.kind] || 'Stop';
    return [pill(label, stop.kind), stop.tyres && pill('Tyres', 'job'), stop.brakes && pill('Brakes', 'job')].filter(Boolean);
  }
  function driverWeightLabel() {
    let saved = {};
    try { saved = JSON.parse(sections.get('portimao-248-ballast-v1')?.value || '{}'); } catch { saved = {}; }
    const weights = saved && saved.weights ? saved.weights : {};
    const name = String(boot.driverName || '').trim();
    let raw = weights[name];
    if (raw == null) {
      const key = Object.keys(weights).find(item => sameName(item, name));
      if (key) raw = weights[key];
    }
    const number = Number(raw);
    if (!Number.isFinite(number) || number <= 0) return 'Not set';
    const rounded = Math.round(number * 10) / 10;
    return (Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)) + ' kg';
  }
  function carNumber() {
    const parsed = Number(sections.get('portimao-team-number-v1')?.value);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : Number(boot.car) || 248;
  }
  function elapsedNow() {
    if (!timing) return null;
    const rate = Number(timing.playbackRate);
    const playback = Number.isFinite(rate) && rate > 0 ? rate : 1;
    if (timing.running === false) return Number(timing.elapsed) || 0;
    return (Number(timing.elapsed) || 0) + (Number(timing.clockAge) || 0) + (performance.now() - timingAt) / 1000 * playback;
  }
  function readJson(key) {
    try { return JSON.parse(sections.get(key)?.value || 'null'); } catch { return null; }
  }
  function refreshPlan() {
    const saved = readJson('portimao-24h-plan-v1');
    const elapsed = elapsedNow();
    race = proposal.liveStints({
      settings: saved?.config, stops: saved?.stops, alternate: readJson('portimao-alternative-plan-v1'),
      edits: readJson('portimao-248-actual-overrides-v1') || {},
      timing: timing && {
        session: (timing.session ?? 'live-waiting') + '-' + carNumber(), elapsed, stints: ourCar(timing.cars)?.stints || [],
        limits: proposal.trackLimitTimes(timing.messages, carNumber()),
      },
      raceSeconds: timing?.clock?.raceSeconds,
    });
    start = raceStart(timing, elapsed, saved?.config?.start || proposal.defaults.start, Date.now(), start);
  }
  function ourCar(cars) {
    const number = carNumber();
    return (cars || []).find(car => Number(car.no) === number) || null;
  }
  function paintTeam(ranking) {
    const ranked = ranking.filter(item => item.place != null);
    const mine = ranked.find(item => sameName(item.driver, boot.driverName));
    text('best-lap', mine ? lapLabel(mine.best) : '—');
    text('team-place', mine ? 'P' + mine.place : '—');
    text('team-of', ranked.length ? 'of ' + ranked.length + (ranked.length === 1 ? ' driver' : ' drivers') + ' with a lap' : 'No laps yet');
    $('team-lines').replaceChildren(...ranking.map(item => {
      const row = document.createElement('tr');
      const you = sameName(item.driver, boot.driverName);
      row.className = you ? 'you' : '';
      for (const value of [you ? 'You' : item.place ? 'P' + item.place : '—', item.driver, item.stint ?? '—',
        item.best == null ? '—' : lapLabel(item.best), item.gap == null ? '—' : '+' + item.gap.toFixed(3), item.laps]) {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.append(cell);
      }
      return row;
    }));
  }
  function paintLines(listId, window) {
    const list = $(listId);
    list.replaceChildren();
    for (const line of window.lines) {
      const row = document.createElement('li');
      row.className = line.you ? 'you' : '';
      const place = document.createElement('span');
      place.textContent = line.you ? 'You' : 'P' + line.place;
      const who = document.createElement('span');
      who.textContent = '#' + line.no + (line.team ? '  ' + line.team : '');
      const gap = document.createElement('span');
      gap.textContent = gapLabel(line.gap);
      row.append(place, who, gap);
      list.append(row);
    }
  }
  function paintCard(prefix, window) {
    if (window.place == null) {
      text(prefix + '-place', '—');
      text(prefix + '-of', '');
      $(prefix + '-lines').replaceChildren();
      return;
    }
    text(prefix + '-place', 'P' + window.place);
    text(prefix + '-of', 'of ' + window.total);
    paintLines(prefix + '-lines', window);
  }
  function offPlan(seconds) {
    const minutes = Math.round(seconds / 60);
    const node = document.createElement('b');
    node.className = 'off-plan';
    node.dataset.off = minutes > 0 ? 'more' : minutes < 0 ? 'less' : 'none';
    node.textContent = minutes ? (minutes > 0 ? '+' : '−') + Math.abs(minutes) + ' min' : 'On plan';
    return node;
  }
  function small(label) {
    const line = document.createElement('small');
    line.textContent = label;
    return line;
  }
  // The main value says what it is (real, expected or planned); the saved plan and the difference follow.
  function valueCell(basis, value, extra, planned, difference) {
    const tag = small(basis);
    const main = document.createElement('strong');
    tag.className = 'basis';
    main.textContent = value;
    const cell = [tag, main];
    if (extra) {
      const more = small(extra);
      more.className = 'race-time';
      cell.push(more);
    }
    if (planned) {
      const plan = small('');
      const word = document.createElement('span');
      plan.className = 'planned';
      word.textContent = 'Planned ';
      plan.append(word, planned);
      cell.push(plan, offPlan(difference));
    }
    return cell;
  }
  function timeCell(seconds, basis, planned) {
    const day = dayTime(seconds);
    const compare = race.live && Number.isFinite(planned);
    return valueCell(basis, day || clock(seconds), day && 'Race ' + clock(seconds),
      compare && (dayTime(planned).slice(-5) || clock(planned)), seconds - planned);
  }
  function paintStints() {
    const team = view === 'team';
    const isMine = stint => sameName(stint.driver, boot.driverName);
    const rows = team ? race.rows : race.rows.filter(isMine);
    const next = JSON.stringify([view, rows, start?.at, race.live]);
    if (next === shownStints) return;
    shownStints = next;
    text('stints-title', team ? 'Team stints' : 'Your stints');
    for (const button of document.querySelectorAll('[data-view]')) {
      button.setAttribute('aria-pressed', String(button.dataset.view === view));
    }
    document.querySelector('.stint-table').dataset.view = view;
    const coming = rows.find(stint => stint.state === 'upcoming');
    $('stints').replaceChildren(...rows.map(stint => {
      const row = document.createElement('tr');
      const driver = [stint.driver || '—'];
      if (isMine(stint)) driver.push(pill('You', 'you'));
      const planned = stint.planned;
      if (race.live && planned && !sameName(planned.driver, stint.driver)) {
        driver.push(small('Planned ' + planned.driver));
      }
      const drive = stint.driverSeconds ?? stint.finish - stint.start;
      const plannedDrive = planned ? planned.finish - planned.start : null;
      const ahead = race.live ? 'Expected' : 'Planned';
      const basis = {
        start: stint.state === 'upcoming' ? ahead : 'Real',
        finish: stint.state === 'upcoming' || stint.state === 'now' ? ahead : 'Real',
        drive: stint.state === 'upcoming' || stint.state === 'now' ? ahead : 'Driven',
      };
      const column = stint.state === 'done' || stint.state === 'pit' ? 'Real' : ahead;
      const state = {
        done: () => pill('Done', 'done'), now: () => pill('In the car', 'now'), pit: () => pill('In the pits', 'pit'),
        upcoming: () => stint === coming ? pill('Next', 'next') : pill('Planned', 'planned'),
      }[stint.state]();
      for (const [name, label, value] of [
        ['number', 'Stint', [String(stint.driverStintNumber ?? stint.number)]], ['driver', 'Driver', driver],
        ['start', 'Start', timeCell(stint.start, basis.start, planned?.start)],
        ['finish', 'Finish', timeCell(stint.finish, basis.finish, planned?.finish)],
        ['drive', 'Drive', valueCell(basis.drive, clock(drive), '',
          race.live && planned && clock(plannedDrive), drive - plannedDrive)],
        ['limits', 'Track limits', limitCell(stint.trackLimits)],
        ['stop', 'After', stopPills(stint.stop)], ['state', '', [state]],
      ]) {
        const cell = document.createElement('td');
        cell.className = 'c-' + name;
        // Phones show labels in place of the header row. A stint in progress has a real start among expected times.
        cell.dataset.label = basis[name] === 'Real' && column === ahead ? 'Real ' + label.toLowerCase() : label;
        cell.append(...value);
        row.append(cell);
      }
      row.dataset.state = stint.state;
      row.dataset.column = column;
      if (race.live && planned) row.dataset.compare = 'Planned';
      if (team && isMine(stint)) row.className = 'mine';
      return row;
    }));
    $('stint-empty').hidden = rows.length > 0;
    $('name-note').hidden = !race.rows.length || race.rows.some(isMine);
  }
  // The stint on the car now, whoever drives it.
  function paintTrackLimits() {
    const stint = race.live ? race.rows.filter(row => row.state !== 'upcoming').at(-1) : null;
    const next = JSON.stringify([stint?.driverStintNumber, stint?.driver, stint?.trackLimits]);
    if (next === shownLimits) return;
    shownLimits = next;
    const status = stint && proposal.trackLimitStatus(stint.trackLimits);
    $('track-limits').dataset.level = status?.level ?? 'clear';
    text('track-limit-count', stint ? stint.trackLimits : '—');
    text('track-limit-stint', stint ? 'Stint ' + stint.driverStintNumber + (stint.driver ? ' · ' + stint.driver : '') : 'No stint on the car yet');
    text('track-limit-status', status?.text ?? '');
  }
  function limitCell(count) {
    if (count == null) return ['—'];
    const level = proposal.trackLimitStatus(count).level;
    return [level === 'clear' ? String(count) : pill(String(count), 'limit')];
  }
  function tick() {
    const mine = race.rows.filter(stint => sameName(stint.driver, boot.driverName));
    const elapsed = elapsedNow();
    const current = mine.find(stint => stint.state === 'now');
    const next = mine.find(stint => stint.state === 'upcoming');
    const target = elapsed == null ? null : current ? current.finish : next ? next.start : null;
    const remaining = target == null ? null : target - elapsed;
    text('countdown', remaining == null ? '—' : remaining < 0 ? 'Due' : clock(remaining));
    text('countdown-label', current ? 'Left in the car' : 'Until you get in');
    if (current) text('hours', 'In the car');
    else if (next && elapsed != null) text('hours', hoursUntil(next.start - elapsed));
    else text('hours', liveTiming ? '—' : 'No live session');
    text('next-stint', next ? dayTime(next.start) || clock(next.start) : 'No further stint');
    text('next-stint-number', next ? 'Stint ' + next.number + (race.live ? ' · expected' : ' · planned') : '');
    text('driven', elapsed == null ? '—' : clock(proposal.drivenSeconds(race.rows, boot.driverName, elapsed)));
    text('driven-plan', elapsed == null ? '' : 'Planned by now ' + clock(proposal.expectedSeconds(race.rows, boot.driverName, elapsed)));
  }
  function paint() {
    refreshPlan();
    tick();
    paintStints();
    paintTrackLimits();
    const car = timing ? ourCar(timing.cars) : null;
    paintTeam(teamRanking(race.rows, car?.lapTimes));
    text('session-name', timing?.name || (liveTiming ? 'Waiting for timing' : 'No live session'));
    text('driver-weight', driverWeightLabel());

    const cars = timing?.cars || [];
    const number = carNumber();
    paintCard('overall', standingsWindow(cars, number));
    const category = car?.category;
    if (category) paintCard('class', standingsWindow(cars, number, category));
    else paintCard('class', {place: null, total: 0, lines: []});
    text('class-kicker', category || 'Class');
  }

  async function loadState() {
    try {
      const response = await fetch(boot.stateUrl, {cache: 'no-store', signal: AbortSignal.timeout(8000)});
      if (!response.ok) return;
      const payload = await response.json();
      sections.clear();
      for (const [key, section] of Object.entries(payload.sections || {})) sections.set(key, section);
      paint();
    } catch {
      // Keep the last plan on screen while the connection recovers.
    }
  }
  async function loadTiming() {
    if (!liveTiming) return;
    try {
      const response = await fetch(boot.timingUrl, {cache: 'no-store', signal: AbortSignal.timeout(8000)});
      if (response.status === 404) {
        liveTiming = false;
        timing = null;
        paint();
        return;
      }
      if (!response.ok) return;
      timing = await response.json();
      timingAt = performance.now();
      paint();
    } catch {
      // Keep the last snapshot and let the countdown coast.
    }
  }

  for (const button of document.querySelectorAll('[data-view]')) {
    button.addEventListener('click', () => { view = button.dataset.view; paintStints(); });
  }
  paint();
  void loadState();
  void loadTiming();
  setInterval(loadState, 5000);
  setInterval(() => { if (liveTiming) void loadTiming(); }, 1000);
  setInterval(tick, 250);
}
