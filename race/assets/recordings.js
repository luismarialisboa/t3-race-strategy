/* One recorded session in short: the car's stints, who drove each one and their best lap.
   Stints and drivers follow the same rules as the desk, with the corrections made there.
   Pit laps count as laps, but never as a best lap. */
function sessionSummary(data, proposal) {
  const read = key => { try { return JSON.parse(data.sections[key] || 'null'); } catch { return null; } };
  const observed = data.car?.stints || [];
  if (!observed.length) return {stints: [], laps: 0, best: null};
  const session = data.session + '-' + data.number;
  const edits = read('portimao-248-actual-overrides-v1') || {};
  const saved = read('portimao-24h-plan-v1');
  const race = proposal.liveStints({
    settings: saved?.config, stops: saved?.stops, alternate: read('portimao-alternative-plan-v1'), edits,
    timing: {session, elapsed: data.elapsed, stints: observed},
  });
  const rows = race.live ? race.rows.filter(row => row.state !== 'upcoming') : [];
  // Without a driver from the desk or the timing, the shared rules fall back to the plan.
  const confirmed = row => {
    const first = row.driverStintNumber ?? row.number;
    const seen = observed[first - 1];
    return Boolean(edits[session]?.[first]?.driver || seen?.driver || seen?.driverIndex != null);
  };
  const stints = rows.map(row => {
    const known = confirmed(row);
    return {number: row.number, driver: known || saved ? row.driver || '' : '', planned: !known && Boolean(saved && row.driver),
      best: null, laps: 0};
  });
  const laps = data.car.lapTimes || [];
  for (const lap of laps) {
    const index = rows.findLastIndex(row => row.start < lap.time);
    if (index < 0) continue;
    stints[index].laps += 1;
    if (lap.condition === 'Pit lap' || !Number.isFinite(lap.seconds)) continue;
    stints[index].best = Math.min(stints[index].best ?? Infinity, lap.seconds);
  }
  const times = stints.map(stint => stint.best).filter(best => best != null);
  return {stints, laps: laps.length, best: times.length ? Math.min(...times) : null};
}

if (typeof module !== 'undefined' && module.exports) module.exports = {sessionSummary};

if (typeof document !== 'undefined') {
  const element = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const lapLabel = seconds => {
    const thousandths = Math.round(seconds * 1000);
    return Math.floor(thousandths / 60000) + ':' + (thousandths % 60000 / 1000).toFixed(3).padStart(6, '0');
  };
  const paint = (box, data) => {
    const summary = sessionSummary(data, window.t3Proposal);
    if (!summary.stints.length) return box.replaceChildren(element('p', 'This car has no stints in the recording.'));
    const totals = element('p');
    const total = (label, value) => totals.append(element('span', label), ' ', element('strong', value), '   ');
    totals.style.whiteSpace = 'pre-wrap';
    total('Car', '#' + data.number);
    total('Stints', summary.stints.length);
    total('Laps', summary.laps);
    total('Best lap', summary.best == null ? '—' : lapLabel(summary.best));
    const table = element('table');
    const head = element('tr');
    for (const label of ['Stint', 'Driver', 'Best lap', 'Laps']) head.append(element('th', label));
    table.append(head, ...summary.stints.map(stint => {
      const row = element('tr');
      const driver = element('td');
      if (stint.driver) {
        const name = element('span', stint.driver);
        name.translate = false;
        driver.append(name);
        if (stint.planned) driver.append(' ', element('small', 'planned', 'muted'));
      } else driver.textContent = 'Not set';
      row.append(element('td', stint.number), driver,
        element('td', stint.best == null ? '—' : lapLabel(stint.best), stint.best != null && stint.best === summary.best ? 'best' : ''),
        element('td', stint.laps));
      return row;
    }));
    const scroll = element('div', null, 'stint-table');
    scroll.append(table);
    box.replaceChildren(totals, scroll);
    if (summary.stints.some(stint => stint.planned || !stint.driver)) box.append(element('p',
      'Planned drivers come from the race plan. To confirm one, choose the driver on the Strategy page during the session.', 'muted'));
  };
  for (const details of document.querySelectorAll('.session-summary')) {
    details.addEventListener('toggle', async () => {
      if (!details.open) return;
      const box = details.querySelector('div');
      if (!box.childElementCount) box.replaceChildren(element('p', 'Loading the session summary.'));
      try {
        const answer = await fetch(details.dataset.url, {headers: {Accept: 'application/json'}});
        if (!answer.ok) throw new Error(answer.status);
        paint(box, await answer.json());
      } catch {
        box.replaceChildren(element('p', 'The session summary could not be loaded. Close and open it to try again.'));
      }
    });
  }
}
