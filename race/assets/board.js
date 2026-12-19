(() => {
  const boot = window.t3Board;
  const proposal = window.t3Proposal;
  const $ = id => document.getElementById(id);
  const views = {car:$('car-view')};
  const tabs = {car:$('tab-car')};
  let teamCar = workspaceCar();
  let sections = {};
  let timing = null;
  let polling = false;
  let stale = false;
  let lastFlag = '';
  let liveDriver = '';
  let seenLapCar = '';
  let seenLapKey = '';
  let gapMemory = {ahead:{car:null, value:null}, behind:{car:null, value:null}};
  let seenNotices = null;
  let noticeSession = null;
  let stateTimer = 0;

  function clock(seconds) {
    if (!Number.isFinite(seconds)) return '—';
    const sign = seconds < 0 ? '−' : '';
    const value = Math.abs(Math.round(seconds));
    return sign + [Math.floor(value / 3600), Math.floor(value / 60) % 60, value % 60]
      .map(part => String(part).padStart(2, '0')).join(':');
  }
  function lapClock(seconds) {
    if (!Number.isFinite(seconds)) return '—';
    const minutes = Math.floor(seconds / 60);
    return minutes + ':' + (seconds % 60).toFixed(3).padStart(6, '0');
  }
  function placesText(delta) {
    if (!Number.isFinite(delta)) return '—';
    if (delta > 0) return '+' + delta;
    if (delta < 0) return '−' + Math.abs(delta);
    return '0';
  }
  function gapText(value) {
    if (value == null) return '—';
    if (typeof value === 'string') return value;
    if (!Number.isFinite(value)) return '—';
    return (value === 0 ? '0.0' : value.toFixed(1)) + 's';
  }
  function text(id, value) { $(id).textContent = value; }
  function setFeed(message, state) {
    const node = $('feed-status');
    node.textContent = message;
    node.dataset.state = state;
  }
  function setIcon(id, name) {
    const node = $(id);
    const href = '#' + name;
    if (node.getAttribute('href') !== href) node.setAttribute('href', href);
  }
  function paintDelta(rootId, valueId, iconId, delta) {
    text(valueId, placesText(delta));
    const sign = delta > 0 ? 'gain' : delta < 0 ? 'loss' : 'even';
    $(rootId).dataset.sign = sign;
    setIcon(iconId, delta > 0 ? 'i-up' : delta < 0 ? 'i-down' : 'i-hold');
  }
  function paintStop(chipId, iconId, valueId, kind) {
    const label = kind === 'long' ? 'Long' : kind === 'short' ? 'Short' : kind === 'finish' ? 'Finish' : '—';
    text(valueId, label);
    $(chipId).dataset.kind = kind || 'none';
    setIcon(iconId, kind === 'long' ? 'i-long' : kind === 'finish' ? 'i-chequer' : 'i-short');
  }
  function paintJobFlags(tyreId, brakeId, extraId, rootId, service) {
    const jobs = service || [];
    const tyres = jobs.includes('Tyres');
    const pads = jobs.includes('Brake pads');
    const extra = jobs.includes('Extra');
    $(tyreId).hidden = !tyres;
    $(brakeId).hidden = !pads;
    $(extraId).hidden = !extra;
    $(rootId).hidden = !(tyres || pads || extra);
  }
  function paintStopJobs(service) {
    paintJobFlags('stop-tyres', 'stop-brakes', 'stop-extra', 'stop-jobs', service);
  }
  function paintNextJobs(service) {
    paintJobFlags('next-tyres', 'next-brakes', 'next-extra', 'next-jobs', service);
  }
  function paintStopCounts(call) {
    const pair = (done, planned) => (Number.isFinite(done) ? done : 0) + ' / ' + (Number.isFinite(planned) ? planned : '—');
    text('long-stops', pair(call?.longDone, call?.longPlanned));
    text('short-stops', pair(call?.shortDone, call?.shortPlanned));
  }
  function paintJobsBlink(left, hot) {
    const jobs = $('stop-jobs');
    if (jobs.hidden) return;
    const urge = hot || (Number.isFinite(left) && left <= 30) ? 'now' : serviceUrge(left);
    if (jobs.dataset.urge !== urge) jobs.dataset.urge = urge;
  }
  function readJson(key) {
    try { return JSON.parse(sections[key]?.value ?? 'null'); }
    catch { return null; }
  }
  function usableCar(value) {
    const number = Number(value);
    return Number.isInteger(number) && number > 0 && number <= 9999 ? number : null;
  }
  function workspaceCar() {
    return usableCar(boot.car) ?? 248;
  }
  function carNumber() {
    return usableCar(sections['portimao-team-number-v1']?.value) ?? workspaceCar();
  }
  function inPits(car) {
    if (!car) return false;
    if (typeof car.inPits === 'boolean') return car.inPits;
    const pit = car.pits?.at(-1);
    return Boolean(pit && pit.exit == null);
  }
  function classificationGap(car, reference, cars) {
    if (!reference || car === reference) return null;
    const laps = reference.laps - car.laps;
    if (laps > 0) return laps + (laps === 1 ? ' lap' : ' laps');
    if (Number.isFinite(car.leader) && Number.isFinite(reference.leader)) return Math.max(0, car.leader - reference.leader);
    const between = cars.slice(cars.indexOf(reference) + 1, cars.indexOf(car) + 1);
    return between.every(item => Number.isFinite(item.ahead)) ? between.reduce((sum, item) => sum + item.ahead, 0) : null;
  }
  function isPenalty(message) {
    return Boolean(message?.sanction) || /penalty/i.test(message?.type || '');
  }
  // A penalty can name several cars, and its reason can name others.
  function isFor(message, car) {
    return (message.sanction?.cars ?? message.cars ?? [message.car]).includes(car.no);
  }
  function messageKey(message) {
    return String(message?.ref || [message?.time, message?.car, message?.text].join('|'));
  }
  function penaltyLabel(message) {
    const sanction = message?.sanction;
    if (sanction?.type === 'time' && Number.isFinite(Number(sanction.seconds))) {
      const seconds = Number(sanction.seconds);
      return seconds + (seconds === 1 ? ' second' : ' seconds');
    }
    if (sanction?.type === 'drive-through') return 'Drive-through';
    if (sanction?.type === 'stop-and-go') return 'Stop and go';
    return message?.type || 'Penalty';
  }
  function stintPenalties(car, stint, messages) {
    const {start,end} = stint;
    return (messages || []).filter(message => {
      if (!isPenalty(message) || !isFor(message, car) || !Number.isFinite(message.time)) return false;
      return message.time >= start && message.time <= end;
    });
  }
  function completedPits(car) {
    return (car?.pits || []).filter(pit => Number.isFinite(pit.entry) && Number.isFinite(pit.exit) && pit.exit >= pit.entry);
  }
  function nearestPit(car, entry) {
    return completedPits(car).reduce((best, pit) => {
      if (!best || Math.abs(pit.entry - entry) < Math.abs(best.entry - entry)) return pit;
      return best;
    }, null);
  }
  function signedPitDelta(delta) {
    const abs = Math.abs(delta);
    const sign = delta > 0.05 ? '+' : delta < -0.05 ? '−' : '';
    if (abs >= 60) return sign + pitElapsedLabel(abs);
    return sign + abs.toFixed(1) + 's';
  }
  function paintLastPit(ours, ahead, behind) {
    const pit = completedPits(ours).at(-1) || null;
    const gap = $('last-pit-gap');
    const target = ahead || behind;
    text('last-pit-time', pit ? pitElapsedLabel(pit.exit - pit.entry) : '—');
    if (!pit) {
      gap.dataset.sign = 'even';
      text('last-pit-gap', ours ? 'No stop yet' : '');
      return;
    }
    if (!target) {
      gap.dataset.sign = 'even';
      text('last-pit-gap', 'No class car');
      return;
    }
    const theirs = nearestPit(target, pit.entry);
    if (!theirs) {
      gap.dataset.sign = 'even';
      text('last-pit-gap', 'No stop from #' + target.no);
      return;
    }
    const delta = (pit.exit - pit.entry) - (theirs.exit - theirs.entry);
    gap.dataset.sign = delta > 0.05 ? 'loss' : delta < -0.05 ? 'gain' : 'even';
    text('last-pit-gap', signedPitDelta(delta) + ' vs #' + target.no + (ahead ? '' : ' behind'));
  }
  function paintPenalties(car, stint) {
    const card = $('penalty-card');
    const list = $('penalty-list');
    const penalties = car ? stintPenalties(car, stint, timing?.messages) : [];
    card.dataset.state = penalties.length ? 'penalty' : 'clear';
    list.replaceChildren();
    if (!penalties.length) {
      const empty = document.createElement('p');
      empty.className = 'penalty-empty';
      empty.textContent = 'None';
      list.append(empty);
      return;
    }
    for (const penalty of penalties.slice(0, 3)) {
      const row = document.createElement('p');
      const label = document.createElement('strong');
      label.textContent = penaltyLabel(penalty);
      row.append(label);
      if (penalty.text) {
        const detail = document.createElement('span');
        detail.textContent = penalty.text;
        row.append(detail);
      }
      list.append(row);
    }
  }
  function servedPenalties(car, elapsed, edits) {
    if (!car) return [];
    const stint = car.stints?.at(-1);
    const start = Number.isFinite(stint?.start) ? stint.start : 0;
    const sessionKey = (timing.session ?? 'live-waiting') + '-' + teamCar;
    const correction = (edits?.[sessionKey] || {})[car.stints?.length] || {};
    const items = [];
    if (correction.stopAndGo) {
      const entry = correction.entry ?? openPitEntry(car, elapsed);
      const held = window.t3Proposal.stopAndGoConflict(timing.neutralizations, entry);
      items.push({label:'Stop and go', text:held ? 'A stop-and-go cannot be served under SC or FCY.' : 'This pit stop serves a stop-and-go.'});
    }
    for (const message of timing?.messages || []) {
      if (!message.sanction || !isFor(message, car)) continue;
      if (!Number.isFinite(message.time) || message.time < start || message.time > elapsed) continue;
      items.push({label:penaltyLabel(message), text:message.text || ''});
    }
    return items;
  }
  let pitClock = null;
  let pitClockTimer = 0;
  let dismissedPit = null;
  function pitElapsedLabel(seconds) {
    const tenths = Math.max(0, Math.floor(seconds * 10));
    const whole = clock(Math.floor(tenths / 10));
    return (tenths < 36000 ? whole.slice(3) : whole) + '.' + (tenths % 10);
  }
  function openPitEntry(car, elapsed) {
    const pit = car?.pits?.at(-1);
    if (pit && pit.exit == null && Number.isFinite(pit.entry) && pit.entry <= elapsed) return pit.entry;
    const stint = car?.stints?.at(-1);
    if (stint && stint.exit == null && Number.isFinite(stint.entry) && stint.entry <= elapsed) return stint.entry;
    return null;
  }
  function paintPitElapsed() {
    if (!pitClock) return;
    const extra = pitClock.running ? (performance.now() - pitClock.receivedAt) * pitClock.rate / 1000 : 0;
    const spent = pitClock.base + extra - pitClock.entry;
    text('modal-elapsed', pitElapsedLabel(spent));
    const target = pitClock.target;
    const hasTarget = Number.isFinite(target);
    $('modal-target-line').hidden = !hasTarget;
    $('modal-left-wrap').hidden = !hasTarget;
    if (!hasTarget) return;
    text('modal-target', pitElapsedLabel(target));
    const left = target - spent;
    paintModalServiceUrge(left);
    const over = left < 0;
    text('modal-left', pitElapsedLabel(Math.abs(left)));
    text('modal-left-label', over ? 'Over' : 'Left');
    $('modal-left-wrap').dataset.sign = over ? 'over' : 'left';
  }
  function syncPitClock(car, elapsed, target) {
    const entry = openPitEntry(car, elapsed);
    const running = Boolean(timing?.running) && entry != null;
    const rate = Number(timing?.playbackRate) || 1;
    const base = elapsed + (running ? Number(timing?.clockAge) || 0 : 0);
    pitClock = entry == null ? null : {
      entry, base, running, rate, receivedAt:performance.now(),
      target:Number.isFinite(target) ? target : null,
    };
    clearInterval(pitClockTimer);
    pitClockTimer = pitClock && running ? setInterval(paintPitElapsed, 100) : 0;
    if (pitClock) paintPitElapsed();
    else {
      text('modal-elapsed', '—');
      $('modal-target-line').hidden = true;
      $('modal-left-wrap').hidden = true;
    }
  }
  function pitVisit(car, elapsed) {
    if (!car || !inPits(car)) return null;
    const entry = openPitEntry(car, elapsed);
    return car.no + ':' + (Number.isFinite(entry) ? entry : 'open');
  }
  function stopPitClock() {
    clearInterval(pitClockTimer);
    pitClockTimer = 0;
    pitClock = null;
  }
  function closePitModal() {
    const ours = (timing?.cars || []).find(car => car.no === teamCar) || null;
    dismissedPit = pitVisit(ours, Number(timing?.elapsed) || 0) || 'closed';
    $('pit-modal').hidden = true;
    stopPitClock();
  }
  function paintPitModal(car, elapsed, call, edits) {
    const modal = $('pit-modal');
    const visit = pitVisit(car, elapsed);
    if (!visit) dismissedPit = null;
    const open = Boolean(visit) && visit !== dismissedPit;
    const wasHidden = modal.hidden;
    modal.hidden = !open;
    if (!open) {
      stopPitClock();
      return;
    }
    if (wasHidden) $('pit-modal-close').focus();
    text('modal-out', car.driver || '—');
    text('modal-in', call?.driver || '—');
    const kind = call?.stopClass === 'long' ? 'Long' : call?.stopClass === 'short' ? 'Short' : '—';
    text('modal-kind', kind);
    $('modal-kind').dataset.kind = call?.stopClass || 'none';
    const service = call?.service || [];
    const tyres = service.includes('Tyres');
    const pads = service.includes('Brake pads');
    const extra = service.includes('Extra');
    text('modal-tyres-text', tyres ? 'Replace tyres' : 'No tyre change');
    text('modal-pads-text', pads ? 'Replace brake pads' : 'No pad change');
    text('modal-extra-text', 'Extra work');
    $('modal-tyres').dataset.on = String(tyres);
    $('modal-pads').dataset.on = String(pads);
    $('modal-extra').dataset.on = String(extra);
    syncPitClock(car, elapsed, call?.pitTarget);
    if (!Number.isFinite(call?.pitTarget)) paintModalServiceUrge(null);
    $('modal-extra').hidden = !extra;
    const penalties = servedPenalties(car, elapsed, edits);
    $('modal-penalty').hidden = !penalties.length;
    const list = $('modal-penalty-list');
    list.replaceChildren();
    for (const item of penalties) {
      const row = document.createElement('p');
      const label = document.createElement('strong');
      label.textContent = item.label;
      row.append(label);
      if (item.text) {
        const detail = document.createElement('span');
        detail.textContent = item.text;
        row.append(detail);
      }
      list.append(row);
    }
  }
  function showToast(message) {
    const stack = $('notice-stack');
    const toast = document.createElement('p');
    toast.className = 'toast';
    toast.dataset.kind = isPenalty(message) ? 'penalty' : 'message';
    const kind = document.createElement('span');
    kind.className = 'toast-kind';
    kind.textContent = message.type || (isPenalty(message) ? 'Decision' : 'Message');
    const body = document.createElement('span');
    body.textContent = message.text || '';
    toast.append(kind, body);
    stack.append(toast);
    while (stack.children.length > 3) stack.firstElementChild.remove();
    setTimeout(() => toast.remove(), 8000);
  }
  function paintNotices(messages) {
    const items = messages || [];
    if (noticeSession !== timing?.session) {
      noticeSession = timing?.session ?? '';
      seenNotices = null;
    }
    if (!seenNotices) {
      seenNotices = new Set(items.map(messageKey));
      return;
    }
    for (const message of items) {
      const key = messageKey(message);
      if (seenNotices.has(key)) continue;
      seenNotices.add(key);
      showToast(message);
    }
  }
  function lastLap(car) {
    return [...(car.lapTimes || [])].reverse().find(lap => Number.isFinite(lap.seconds)) || null;
  }
  function stintBest(car, stint) {
    const {start,end,visits} = stint;
    let best = null;
    for (const lap of car.lapTimes || []) {
      if (lap.condition === 'Pit lap' || !Number.isFinite(lap.seconds)) continue;
      const at = Number(lap.time);
      if (Number.isFinite(at)) {
        if (at <= start || at > end || visits.some(pit=>at > pit.entry && at <= (pit.exit ?? end))) continue;
      } else if (lap.driver !== car.stints?.at(-1)?.driver) continue;
      if (best == null || lap.seconds < best) best = lap.seconds;
    }
    return best;
  }
  function carBest(car) {
    const laps = (car.lapTimes || []).filter(lap => lap.condition !== 'Pit lap' && Number.isFinite(lap.seconds));
    return laps.reduce((best, lap) => {
      if (!best || lap.seconds < best.seconds || (lap.seconds === best.seconds && (lap.time ?? 0) < (best.time ?? 0))) return lap;
      return best;
    }, null);
  }
  function flagName(flag) {
    return {Green:'GREEN', SC:'SAFETY CAR', FCY:'FULL COURSE YELLOW', 'Code 60':'CODE 60', Red:'RED FLAG', Finished:'FINISHED'}[flag] || flag || 'WAITING';
  }
  function showView(name) {
    const view = views[name] ? name : 'car';
    for (const key of Object.keys(views)) {
      views[key].hidden = key !== view;
      tabs[key].setAttribute('aria-pressed', String(key === view));
    }
    if (location.hash !== '#' + view) history.replaceState(null, '', '#' + view);
  }
  function paintWindow(window, elapsed) {
    const cell = $('window-cell');
    const value = $('window-value');
    if (!window) {
      cell.dataset.state = 'wait';
      value.dataset.kind = 'words';
      text('window-value', '—');
      text('window-detail', '');
      return;
    }
    if (window.inPit) {
      cell.dataset.state = 'pit';
      value.dataset.kind = 'words';
      text('window-value', 'In the pits');
      text('window-detail', window.earliest == null ? '' : clock(window.earliest) + ' – ' + clock(window.latest));
      return;
    }
    if (window.earliest == null) {
      cell.dataset.state = 'wait';
      value.dataset.kind = 'words';
      text('window-value', 'No window');
      text('window-detail', '');
      return;
    }
    if (elapsed > window.latest) {
      cell.dataset.state = 'closed';
      value.dataset.kind = 'words';
      text('window-value', 'Closed');
      text('window-detail', 'Closed at ' + clock(window.latest));
      return;
    }
    if (elapsed >= window.earliest) {
      cell.dataset.state = 'open';
      value.dataset.kind = 'words';
      text('window-value', 'Open');
      text('window-detail', 'Closes ' + clock(window.latest));
      return;
    }
    cell.dataset.state = 'wait';
    value.dataset.kind = 'time';
    text('window-value', clock(window.earliest - elapsed));
    text('window-detail', 'Opens ' + clock(window.earliest) + ' · closes ' + clock(window.latest));
  }
  function nearWindow(list, index) {
    if (index < 0 || !list.length) return [];
    const count = Math.min(3, list.length);
    let start = Math.max(0, index - 1);
    if (start + count > list.length) start = Math.max(0, list.length - count);
    return list.slice(start, start + count).map((car, offset) => ({car, place: start + offset + 1}));
  }
  function standingsGap(value) {
    if (value == null || value === 0) return '—';
    if (typeof value === 'string') return '+' + value;
    if (!Number.isFinite(value)) return '—';
    return '+' + value.toFixed(1) + 's';
  }
  function paintNear(id, list, index) {
    const root = $(id);
    root.replaceChildren();
    const leader = list[0];
    for (const row of nearWindow(list, index)) {
      const line = document.createElement('p');
      if (row.car.no === teamCar) line.dataset.us = 'true';
      const pos = document.createElement('span');
      pos.className = 'near-pos';
      pos.textContent = 'P' + row.place;
      const no = document.createElement('span');
      no.className = 'near-no';
      no.textContent = '#' + row.car.no;
      const who = document.createElement('span');
      who.className = 'near-who';
      who.textContent = row.car.team || row.car.driver || '—';
      const gap = document.createElement('span');
      gap.className = 'near-gap';
      gap.textContent = standingsGap(classificationGap(row.car, leader, list));
      line.append(pos, no, who, gap);
      root.append(line);
    }
  }
  function paintRival(role, car, gap, chasing, emptyTeam) {
    text(role + '-label', role === 'ahead' ? 'Next in class' : 'Car behind');
    if (!car) {
      text(role + '-no', '—');
      text(role + '-team', emptyTeam);
      text(role + '-driver', '');
      text(role + '-gap', '—');
      text(role + '-trend-label', '');
      $(role + '-trend').hidden = true;
      $(role + '-pits').hidden = true;
      gapMemory[role] = {car:null, value:null};
      return;
    }
    text(role + '-no', '#' + car.no);
    text(role + '-team', car.team || '—');
    text(role + '-driver', car.driver || 'Driver unknown');
    text(role + '-gap', gapText(gap));
    const pitted = inPits(car);
    text(role + '-pits-label', pitted ? 'In the pits' : 'On track');
    $(role + '-pits').hidden = false;
    $(role + '-pits').dataset.where = pitted ? 'pit' : 'track';
    setIcon(role + '-where-icon', pitted ? 'i-garage' : 'i-car');
    const memory = gapMemory[role];
    let trend = '';
    if (typeof gap === 'number') {
      if (memory.car === car.no && Number.isFinite(memory.value)) {
        const change = gap - memory.value;
        trend = change < -0.05 ? 'Closing' : change > 0.05 ? 'Opening' : 'Holding';
      }
      gapMemory[role] = {car:car.no, value:gap};
    } else gapMemory[role] = {car:car.no, value:null};
    text(role + '-trend-label', trend);
    $(role + '-trend').hidden = !trend;
    const sign = !trend || trend === 'Holding' ? 'even' : trend === 'Closing' ? (chasing ? 'gain' : 'loss') : (chasing ? 'loss' : 'gain');
    $(role + '-trend').dataset.sign = sign;
    setIcon(role + '-trend-icon', trend === 'Closing' ? 'i-close' : trend === 'Opening' ? 'i-open' : 'i-hold');
  }
  function paintCar(cars, ours, elapsed) {
    const overallIndex = cars.findIndex(car => car.no === teamCar);
    const inClass = ours?.category ? cars.filter(car => car.category === ours.category) : cars;
    const classIndex = inClass.findIndex(car => car.no === teamCar);
    text('overall-pos', overallIndex >= 0 ? 'P' + (overallIndex + 1) : '—');
    text('overall-of', overallIndex >= 0 ? 'of ' + cars.length : '');
    text('class-pos', classIndex >= 0 ? 'P' + (classIndex + 1) : '—');
    text('class-of', classIndex >= 0 ? 'of ' + inClass.length : '');
    text('class-name-text', ours?.category || 'Class');
    const overallDelta = ours && Number.isFinite(ours.startPos) && overallIndex >= 0 ? ours.startPos - (overallIndex + 1) : null;
    const classDelta = ours && Number.isFinite(ours.startClassPos) && classIndex >= 0 ? ours.startClassPos - (classIndex + 1) : null;
    paintDelta('overall-delta', 'overall-delta-value', 'overall-arrow', overallDelta);
    paintDelta('class-delta', 'class-delta-value', 'class-arrow', classDelta);
    const stintOverall = ours && Number.isFinite(ours.stintPos) && overallIndex >= 0 ? ours.stintPos - (overallIndex + 1) : null;
    const stintClass = ours && Number.isFinite(ours.stintClassPos) && classIndex >= 0 ? ours.stintClassPos - (classIndex + 1) : null;
    paintDelta('overall-stint-delta', 'overall-stint-value', 'overall-stint-arrow', stintOverall);
    paintDelta('class-stint-delta', 'class-stint-value', 'class-stint-arrow', stintClass);
    paintNear('overall-near', cars, overallIndex);
    paintNear('class-near', inClass, classIndex);
    const deltaCaption = boot.source === 'simulation' ? 'From start' : 'Since first classification';
    for (const node of document.querySelectorAll('.delta-caption')) node.textContent = deltaCaption;
    const ahead = classIndex > 0 ? inClass[classIndex - 1] : null;
    const behind = classIndex >= 0 ? inClass[classIndex + 1] : null;
    paintRival('ahead', ahead, ahead ? classificationGap(ours, ahead, inClass) : null, true, ours ? 'Class lead' : 'Waiting for the car');
    paintRival('behind', behind, behind ? classificationGap(behind, ours, inClass) : null, false, 'No car behind');
    const lap = ours ? lastLap(ours) : null;
    const plan = readJson('portimao-24h-plan-v1');
    const alternate = readJson('portimao-alternative-plan-v1');
    const edits = readJson('portimao-248-actual-overrides-v1') || {};
    const session = (timing.session ?? 'live-waiting') + '-' + teamCar;
    const driverStint = proposal.currentDriverStint({elapsed,stints:ours?.stints || []},
      edits[session] ?? {},plan?.config);
    const stint = ours ? stintBest(ours,driverStint) : null;
    const record = ours ? carBest(ours) : null;
    const sessionBest = sessionBestSeconds(cars);
    text('last-lap', lap ? lapClock(lap.seconds) : '—');
    paintLastLap(ours, lap, cars, sessionBest);
    text('stint-best', Number.isFinite(stint) ? lapClock(stint) : '—');
    paintLapGap('stint-best-gap', stint, sessionBest);
    $('stint-best-card').dataset.lap = lapMark(stint, sessionBest);
    text('car-best', record ? lapClock(record.seconds) : '—');
    text('car-best-driver', record?.driver || '—');
    text('stint-time', ours ? clock(Math.max(0,driverStint.end-driverStint.start)) : '—');
    paintPenalties(ours, driverStint);
    paintLastPit(ours, ahead, behind);
    const where = ours ? (inPits(ours) ? 'pit' : 'track') : 'wait';
    $('car-state').dataset.where = where;
    setIcon('where-icon', where === 'pit' ? 'i-garage' : where === 'track' ? 'i-car' : 'i-clock');
    text('car-state-label', where === 'pit' ? 'In the pits' : where === 'track' ? 'On track' : 'Not in the feed');
    const planned = proposal.nextPitCall({
      settings:plan?.config, stops:plan?.stops, alternate, edits,
      timing:{
        session,
        elapsed, stints:ours?.stints || [], lapTimes:(ours?.lapTimes || []).map(item => item.time),
      },
      inPits:inPits(ours), raceSeconds:timing.clock?.raceSeconds,
    });
    // The card, the crew banner and its alerts all count down to the latest pit entry.
    const call = {...planned, ...proposal.latestPitCall(planned, elapsed)};
    const pit = $('pit-card');
    pit.dataset.state = call.state;
    paintStop('stop-chip', 'stop-icon', 'stop-class', call.stopClass);
    paintStopJobs(call.service);
    paintNextJobs(call.nextService);
    paintJobsBlink(call.timeLeft, inPits(ours));
    paintStopCounts(call);
    paintStop('next-chip', 'next-icon', 'next-class', call.nextClass);
    text('stop-kicker', Number.isInteger(call.stint) ? 'Stint ' + call.stint : 'Stint');
    text('next-kicker', Number.isInteger(call.nextStint) ? 'Stint ' + call.nextStint : 'Stint');
    text('stint-kicker', Number.isInteger(call.stint) ? 'Stint ' + call.stint : 'This stint');
    paintWindow(call.window, elapsed);
    paintPitModal(ours, elapsed, call, edits);
    paintServiceBanner(call, inPits(ours));
    text('pit-driver', call.driver || '—');
    text('pit-message', call.message || '');
    $('pit-message').hidden = !call.message;
    if (call.state === 'none' || !Number.isFinite(call.timeLeft)) {
      setIcon('pit-kicker-icon', 'i-watch');
      text('pit-kicker-text', 'Next pit');
      $('pit-time').hidden = true;
      text('pit-laps-text', '');
      text('pit-note', call.driver ? 'Next on the plan' : '');
      if (!call.message) {
        text('pit-message', 'No further stop');
        $('pit-message').hidden = false;
      }
      syncNextPitClock(null);
      return;
    }
    $('pit-time').hidden = false;
    $('pit-time').dataset.kind = 'time';
    const overdue = call.state === 'overdue';
    setIcon('pit-kicker-icon', call.state === 'exit' ? 'i-garage' : overdue ? 'i-clock' : 'i-watch');
    text('pit-kicker-text', call.state === 'exit' ? 'Pit exit' : overdue ? 'Pit overdue' : call.latest ? 'Max time to pit' : 'Next pit');
    text('pit-laps-text', '');
    text('pit-note', call.state === 'exit' ? 'Getting in' : overdue ? 'Still out' : 'Gets in next');
    syncNextPitClock(call, Number(plan?.config?.pace) || 145);
  }
  let nextPitClock = null;
  let nextPitTimer = 0;
  const serviceWords = {prepare:'Prepare', ready:'Get ready', standby:'Stand by', now:'Now'};
  function serviceUrge(seconds) {
    if (!Number.isFinite(seconds)) return 'prepare';
    if (seconds <= 120) return 'standby';
    if (seconds <= 600) return 'ready';
    return 'prepare';
  }
  function paintModalServiceUrge(left) {
    const urge = !Number.isFinite(left) ? 'prepare' : left <= 30 ? 'now' : serviceUrge(left);
    for (const id of ['modal-tyres', 'modal-pads', 'modal-extra']) {
      const node = $(id);
      if (node.dataset.on === 'true') node.dataset.urge = urge;
    }
  }
  function paintServiceBanner(call, pitted) {
    const jobs = (call.state === 'pit' || call.state === 'exit' || call.state === 'overdue') ? (call.service || []) : [];
    $('svc-tyres').hidden = !jobs.includes('Tyres');
    $('svc-brakes').hidden = !jobs.includes('Brake pads');
    $('svc-extra').hidden = !jobs.includes('Extra');
    const banner = $('service-banner');
    banner.hidden = !jobs.length;
    if (!jobs.length) {
      banner.dataset.lock = '';
      return;
    }
    banner.dataset.lock = pitted ? 'now' : '';
    const urge = pitted ? 'now' : serviceUrge(call.timeLeft);
    banner.dataset.urge = urge;
    text('svc-when', serviceWords[urge]);
    text('svc-clock', Number.isFinite(call.timeLeft) ? clock(Math.abs(call.timeLeft)) : '');
  }
  function paintServiceTick(left) {
    const banner = $('service-banner');
    paintJobsBlink(left, banner.dataset.lock === 'now');
    if (banner.hidden || !Number.isFinite(left)) return;
    text('svc-clock', clock(Math.abs(left)));
    const urge = banner.dataset.lock === 'now' ? 'now' : serviceUrge(left);
    if (banner.dataset.urge === urge) return;
    banner.dataset.urge = urge;
    text('svc-when', serviceWords[urge]);
  }
  function paintNextPitTime() {
    if (!nextPitClock) return;
    const extra = nextPitClock.running ? (performance.now() - nextPitClock.receivedAt) * nextPitClock.rate / 1000 : 0;
    const left = nextPitClock.timeLeft - extra;
    paintServiceTick(left);
    if ($('pit-time').hidden) return;
    text('pit-time', clock(Math.abs(left)));
    if (!nextPitClock.showLaps || left < 0) {
      text('pit-laps-text', '');
      return;
    }
    const laps = Math.max(0, Math.floor(left / nextPitClock.pace));
    text('pit-laps-text', laps + (laps === 1 ? ' lap' : ' laps'));
  }
  function syncNextPitClock(call, pace) {
    clearInterval(nextPitTimer);
    if (!call || !Number.isFinite(call.timeLeft)) {
      nextPitClock = null;
      nextPitTimer = 0;
      return;
    }
    const running = Boolean(timing?.running);
    nextPitClock = {
      timeLeft:call.timeLeft, pace:pace || 145, showLaps:call.state === 'pit',
      running, rate:Number(timing?.playbackRate) || 1, receivedAt:performance.now(),
    };
    nextPitTimer = running ? setInterval(paintNextPitTime, 100) : 0;
    paintNextPitTime();
  }
  function paint() {
    const cars = timing?.cars || [];
    const ours = cars.find(car => car.no === teamCar) || null;
    const elapsed = Number(timing?.elapsed) || 0;
    const flag = timing?.flag || '';
    document.body.dataset.flag = flag || 'none';
    $('flag-banner').dataset.state = flag || 'none';
    text('flag-text', flagName(flag));
    setIcon('flag-icon', flag === 'Finished' ? 'i-chequer' : 'i-flag');
    if (lastFlag && flag && flag !== lastFlag) {
      document.body.classList.remove('flag-flash');
      void document.body.offsetWidth;
      document.body.classList.add('flag-flash');
    }
    lastFlag = flag;
    text('car-no', '#' + teamCar);
    text('car-team', ours?.team || 'Waiting for timing');
    const corrections = readJson('portimao-248-actual-overrides-v1')?.[(timing?.session ?? 'live-waiting') + '-' + teamCar];
    const driver = ours ? proposal.driverOnCar(ours.stints || [], corrections) || ours.driver : '';
    text('car-driver-name', driver || '—');
    paintDriverPhoto(driver);
    const plannedRemaining = Number(readJson('portimao-24h-plan-v1')?.config?.hours) * 3600;
    const remaining = Number.isFinite(timing?.remaining) ? timing.remaining
      : Number.isFinite(plannedRemaining) ? Math.max(0, plannedRemaining - elapsed) : null;
    text('remaining-text', Number.isFinite(remaining) ? clock(remaining) : '—');
    paintRaceProgress(elapsed, remaining, plannedRemaining);
    document.body.classList.toggle('stale', stale);
    setFeed(stale ? 'Timing delayed' : (timing?.status || 'Live'), stale ? 'stale' : 'live');
    document.title = boot.name + ' · Pit TV · #' + teamCar;
    text('workspace-label', boot.name + ' · #' + teamCar);
    paintCar(cars, ours, elapsed);
    paintNotices(timing?.messages);
    fitDriverName();
    fitFullScreen();
    noteDriverArrival();
  }
  function sessionBestSeconds(cars, skip) {
    let fastest = null;
    for (const car of cars || []) {
      for (const item of car.lapTimes || []) {
        if (item === skip || item.condition === 'Pit lap' || !Number.isFinite(item.seconds)) continue;
        if (fastest == null || item.seconds < fastest) fastest = item.seconds;
      }
    }
    return fastest;
  }
  function lapMark(seconds, best) {
    if (!Number.isFinite(seconds) || best == null) return '';
    const delta = seconds - best;
    if (delta <= 0.0005) return 'best';
    if (delta <= 0.7) return 'close';
    return 'slow';
  }
  function paintLapGap(id, seconds, best) {
    const node = $(id);
    const mark = lapMark(seconds, best);
    if (!mark) {
      node.dataset.sign = 'even';
      text(id, '—');
      return;
    }
    if (mark === 'best') {
      node.dataset.sign = 'best';
      text(id, 'Session best');
      return;
    }
    node.dataset.sign = mark === 'close' ? 'close' : 'loss';
    text(id, '+' + (seconds - best).toFixed(3));
  }
  function paintLastLap(car, lap, cars, best) {
    const card = $('last-lap-card');
    paintLapGap('last-lap-gap', lap?.seconds, best);
    const mark = lapMark(lap?.seconds, best);
    card.dataset.lap = mark;
    const scope = (timing?.session || '') + ':' + teamCar;
    const key = lap && Number.isFinite(lap.seconds) ? String(lap.time ?? lap.no ?? lap.seconds) : '';
    if (scope !== seenLapCar) {
      seenLapCar = scope;
      seenLapKey = key;
      card.classList.remove('lap-flash');
      return;
    }
    if (!key || key === seenLapKey || lap.condition === 'Pit lap' || !mark) return;
    seenLapKey = key;
    card.classList.remove('lap-flash');
    void card.offsetWidth;
    card.classList.add('lap-flash');
  }
  function paintRaceProgress(elapsed, remaining, planned) {
    text('active-session', timing?.name || boot.name || 'Waiting for timing');
    const total = Number.isFinite(timing?.duration) ? timing.duration
      : Number.isFinite(remaining) ? elapsed + remaining
      : Number.isFinite(planned) ? planned : null;
    const bar = $('race-progress');
    const known = Number.isFinite(total) && total > 0 && Number.isFinite(elapsed);
    bar.hidden = !known;
    if (known) {
      bar.max = total;
      bar.value = Math.min(total, Math.max(0, elapsed));
    }
    const pct = known ? Math.min(100, Math.max(0, Math.round(elapsed / total * 100))) : null;
    const parts = [];
    if (Number.isFinite(elapsed) && timing) parts.push(clock(elapsed) + ' elapsed');
    if (Number.isFinite(remaining)) parts.push(clock(remaining) + ' left');
    if (pct != null) parts.push(pct + '%');
    text('race-progress-clock', parts.join(' · ') || '—');
  }
  // Only drivers who uploaded a photo have one; a photo that fails to load stays hidden.
  function paintDriverPhoto(driver) {
    const photo = $('car-driver-photo');
    const url = boot.driverPhotos?.[String(driver || '').trim()] || '';
    if ((photo.getAttribute('src') || '') === url) return;
    photo.hidden = !url;
    photo.onerror = () => { photo.hidden = true; fitDriverName(); };
    if (url) photo.src = url;
    else photo.removeAttribute('src');
  }
  function noteDriverArrival() {
    const name = $('car-driver-name');
    const onTrack = $('car-state').dataset.where === 'track' && name.textContent && name.textContent !== '—';
    const key = onTrack ? name.textContent : '';
    const arrived = key && key !== liveDriver;
    liveDriver = key;
    if (!arrived) return;
    name.classList.remove('driver-arrive');
    void name.offsetWidth;
    name.classList.add('driver-arrive');
  }
  function fitDriverName() {
    const slot = $('car-driver');
    const name = $('car-driver-name');
    const onTrack = $('car-state').dataset.where === 'track' && name.textContent && name.textContent !== '—';
    if (!onTrack) {
      name.style.fontSize = '';
      return;
    }
    const max = parseFloat(getComputedStyle(slot).fontSize) || 40;
    const row = slot.querySelector('.driver-who');
    name.style.fontSize = '16px';
    const photo = $('car-driver-photo');
    const available = row.clientWidth - (photo.hidden ? 0 : photo.offsetWidth + (parseFloat(getComputedStyle(row).columnGap) || 0));
    if (available < 48) return;
    let size = max;
    name.style.fontSize = size + 'px';
    let guard = 0;
    while (guard++ < 48 && size > 22 && name.scrollWidth > available) {
      size -= 2;
      name.style.fontSize = size + 'px';
    }
  }
  async function loadState() {
    const response = await fetch(boot.stateUrl, {cache:'no-store', signal:AbortSignal.timeout(8000)});
    if (response.redirected || response.status === 401) {
      location.assign('/login/');
      return;
    }
    if (!response.ok) return;
    const body = await response.json();
    sections = body.sections || {};
    teamCar = carNumber();
  }
  async function pollTiming() {
    if (polling) return;
    polling = true;
    try {
      const response = await fetch(boot.timingUrl, {cache:'no-store', signal:AbortSignal.timeout(6000)});
      if (response.redirected || response.status === 401) {
        location.assign('/login/');
        return;
      }
      if (response.status === 404) {
        stale = false;
        timing = null;
        document.body.dataset.flag = 'none';
        text('flag-text', 'NO LIVE TIMING');
        setIcon('flag-icon', 'i-flag');
        setFeed('This workspace has no live timing', 'off');
        text('car-no', '#' + teamCar);
        text('workspace-label', boot.name + ' · #' + teamCar);
        text('car-team', boot.name);
        return;
      }
      if (!response.ok) throw new Error('unavailable');
      timing = await response.json();
      stale = Number(timing.clockAge) > 8;
      paint();
    } catch {
      stale = true;
      if (timing) paint();
      else setFeed('Timing delayed', 'stale');
    } finally {
      polling = false;
    }
  }
  for (const [name, button] of Object.entries(tabs)) button.onclick = () => showView(name);
  window.addEventListener('hashchange', () => showView(location.hash.slice(1)));
  window.addEventListener('resize', () => { fitDriverName(); fitFullScreen(true); });
  window.addEventListener('keydown', event => {
    if (event.key === '1') showView('car');
    if (event.key === 'Escape' && !$('pit-modal').hidden) {
      event.preventDefault();
      closePitModal();
    }
  });
  $('pit-modal-close').onclick = closePitModal;
  $('pit-modal').onclick = event => {
    if (event.target === event.currentTarget) closePitModal();
  };
  const fullScreen = $('full-screen');
  const browserFull = window.matchMedia('(display-mode: fullscreen)');
  let onlyHeaders = false; // Where the browser refuses full screen, the board still fills the window.
  let fitted = null;
  let controlsTimer = 0;
  function isFull() {
    return onlyHeaders || document.fullscreenElement != null || browserFull.matches;
  }
  function clipped(box) {
    return [box, ...box.querySelectorAll('.card, .status-cell, .pit-line')].some(node => node.scrollWidth > node.clientWidth + 1);
  }
  function largestScale(box, width, height, maxWidth) {
    let low = .15;
    let high = 8;
    for (let step = 0; step < 10; step++) {
      const scale = Math.sqrt(low * high);
      box.style.width = Math.min(maxWidth, width / scale) + 'px';
      if (box.offsetHeight <= height / scale && !clipped(box)) low = scale;
      else high = scale;
    }
    return low;
  }
  function bestFit(box, layouts, width, height, maxWidth = Infinity) {
    box.style.height = 'auto';
    const options = layouts.map(layout => {
      box.dataset.layout = layout;
      return {layout, scale:largestScale(box, width, height, maxWidth)};
    });
    return options.reduce((best, option) => option.scale > best.scale ? option : best);
  }
  function applyStage(fit) {
    const stage = $('board-stage');
    stage.dataset.layout = fit.layout;
    stage.style.width = window.innerWidth / fit.scale + 'px';
    stage.style.height = window.innerHeight / fit.scale + 'px';
    stage.style.transform = `scale(${fit.scale})`;
  }
  function fitFullScreen(force) {
    if (!document.body.classList.contains('filling')) return;
    const stage = $('board-stage');
    const card = $('pit-modal').querySelector('.pit-modal-card');
    const overflows = stage.scrollHeight > stage.clientHeight + 1 || clipped(stage);
    if (force || !fitted || overflows || Date.now() - fitted.at > 5000) {
      $('car-driver-name').style.fontSize = '22px';
      const fit = bestFit(stage, ['wide', 'tall', 'narrow'], window.innerWidth, window.innerHeight);
      // Small gains are ignored, so the board does not keep changing size while people read it.
      const keep = !force && fitted && !overflows && Math.abs(fit.scale / fitted.scale - 1) < .05;
      fitted = {...(keep ? fitted : fit), at:Date.now()};
      applyStage(fitted);
      fitDriverName();
    }
    if (!$('pit-modal').hidden) {
      const width = window.innerWidth - 24;
      const fit = bestFit(card, ['wide', 'tall'], width, window.innerHeight - 24, 1180);
      card.dataset.layout = fit.layout;
      card.style.width = Math.min(1180, width / fit.scale) + 'px';
      card.style.transform = `translate(-50%, -50%) scale(${fit.scale})`;
    }
  }
  function showControls() {
    document.body.classList.add('controls');
    clearTimeout(controlsTimer);
    controlsTimer = setTimeout(() => document.body.classList.remove('controls'), 3000);
  }
  function paintFullScreen() {
    const on = isFull();
    document.body.classList.toggle('filling', on);
    text('full-screen-label', on ? 'Exit full screen' : 'Full screen');
    setIcon('full-screen-icon', on ? 'i-exit-full' : 'i-full');
    // The browser's own full screen (F11) can only be left with its own key.
    fullScreen.hidden = on && !onlyHeaders && document.fullscreenElement == null;
    fitted = null;
    if (on) {
      window.scrollTo(0, 0);
      showControls();
      fitFullScreen(true);
      return;
    }
    for (const box of [$('board-stage'), $('pit-modal').querySelector('.pit-modal-card')]) {
      box.removeAttribute('style');
      delete box.dataset.layout;
    }
    fitDriverName();
  }
  fullScreen.onclick = async () => {
    if (isFull()) {
      onlyHeaders = false;
      if (document.fullscreenElement) await document.exitFullscreen().catch(() => {});
      paintFullScreen();
      return;
    }
    // Fill the window at once: some browsers refuse full screen, and others never answer.
    onlyHeaders = true;
    paintFullScreen();
    try {
      await document.documentElement.requestFullscreen();
    } catch { /* The board keeps filling the window. */ }
  };
  document.addEventListener('fullscreenchange', () => {
    onlyHeaders = false;
    paintFullScreen();
  });
  browserFull.addEventListener('change', paintFullScreen);
  for (const name of ['pointermove', 'pointerdown', 'keydown']) window.addEventListener(name, showControls);
  window.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !onlyHeaders || event.defaultPrevented) return;
    onlyHeaders = false;
    paintFullScreen();
  });
  paintFullScreen();
  showView(location.hash.slice(1));
  loadState().finally(() => {
    pollTiming();
    setInterval(pollTiming, 1000);
    stateTimer = setInterval(() => { loadState().catch(() => {}); }, 5000);
  });
})();
