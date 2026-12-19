/* Read-only copy of the Actual race strategy proposal. The engineer page keeps its own copy. */
const defaults = {start:'2026-12-19T16:00',hours:'24',min:'60',max:'95',shortCount:'10',longCount:'5',short:'120',long:'360',
  drivers:'Driver 1, Driver 2, Driver 3, Driver 4, Driver 5',mode:'even',pace:'145',fuel:'35',burnHour:'14',
  reserve:'4',refuelRate:'20',swap:'25',tyres:'70',brakes:'210',transit:'30'};
const raceDuration = settings => Math.round((Number(settings.hours) || 24)*3600);
const shortMinimum = 120;
const longMinimum = 360;

function stopKindByTime(seconds) {
  return seconds >= longMinimum ? 'long' : seconds > shortMinimum ? 'short' : 'other';
}
function driversOf(config) {
  return [...new Set(String(config.drivers || '').split(',').map(name => name.trim()).filter(Boolean))];
}
function newStops(config) {
  const count = +config.shortCount + +config.longCount;
  return Array.from({length:count}, (_, index) => {
    const number = index + 1;
    const long = Math.floor(number * config.longCount / count) > Math.floor(index * config.longCount / count);
    const brakes = long && number === Math.floor(count * .6);
    return {kind:long ? 'long' : 'short', tyres:long && number < count && !brakes, brakes, extra:0};
  });
}
function minimumStint(settings) {
  return Math.ceil(Number(settings.min ?? defaults.min)*60);
}
/* The stint that ends the race may be shorter than the minimum. It still needs one lap. */
function lastStintMinimum(settings) {
  return Math.min(minimumStint(settings),Math.max(1,Math.ceil(Number(settings.pace))));
}
/* A stop-and-go cannot be started under SC or FCY. One already being served when the period begins stays valid.
   Returns the period active at pit entry, or an empty text. */
function stopAndGoConflict(periods,entry) {
  if (!Number.isFinite(entry)) return '';
  return (periods ?? []).find(period=>/^(sc|safety car|fcy|full course yellow)$/i.test(period.label) &&
    entry >= period.from && entry < period.to)?.label ?? '';
}
function allocate(config, count, budget) {
  const drivers = driversOf(config);
  const order = Array.from({length:count}, (_, index) => {
    const assigned = config.stintDrivers?.[index];
    return drivers.includes(assigned) ? assigned : drivers[index % drivers.length];
  });
  const turns = new Map();
  for (const driver of order) turns.set(driver,(turns.get(driver) ?? 0) + 1);
  const targets = order.map(driver=>
    config.mode === 'balance' ? budget / turns.size / turns.get(driver) : budget / count);
  const minimums = targets.map((_,index)=>index === count-1 ? lastStintMinimum(config) : minimumStint(config));
  const required = minimums.reduce((sum,value)=>sum+value,0);
  if (budget >= required && targets.some((seconds,index)=>seconds<minimums[index])) {
    const surplus = budget-required;
    const weights = targets.map((seconds,index)=>Math.max(0,seconds-minimums[index]));
    const total = weights.reduce((sum,value)=>sum+value,0);
    targets.forEach((value,index)=>{targets[index] = minimums[index]+(total ? surplus*weights[index]/total : 0);});
  }
  let allocated = 0, target = 0;
  return order.map((driver,index) => {
    target += targets[index];
    const rounded = Math.round(target);
    const seconds = rounded - allocated;
    allocated = rounded;
    return {driver,seconds};
  });
}
function stopBudget(config,stop,estimatedLitres) {
  const litres = stop.fuelAdded ?? estimatedLitres;
  const refuelSeconds = Math.ceil(litres / Number(config.refuelRate) * 60 - 1e-8);
  const work = refuelSeconds + +config.swap + (stop.tyres ? +config.tyres : 0) +
    (stop.brakes ? +config.brakes : 0) + (Number(stop.extra) || 0);
  const minimum = +config[stop.kind];
  const required = work + +config.transit;
  return {...stop,litres,refuelSeconds,total:Math.max(minimum,required),spare:minimum-required};
}
function fuelUsed(config,seconds) {
  return Math.max(0,seconds) * Number(config.burnHour) / 3600;
}
function fuelForStint(settings,seconds,startingFuel,stop,fuelOverride) {
  const estimate = startingFuel-fuelUsed(settings,seconds);
  const fuel = Number.isFinite(fuelOverride) ? fuelOverride : estimate;
  const target = Number(settings.fuel);
  const budget = stop ? stopBudget(settings,stop,Math.min(target,Math.max(0,target-fuel))) : null;
  const after = budget ? Math.min(35,Math.max(0,fuel)+budget.litres) : Math.max(0,fuel);
  return {fuel,estimate,stop:budget,startingFuel,after};
}
function simulate(config, stops) {
  function allocateBudget(budget) {
    const slots = allocate(config,stops.length + 1,budget);
    let fuel = Number(config.fuel);
    const pit = stops.map((stop,index)=>{
      const result = fuelForStint(config,slots[index].seconds,fuel,stop,config.fuelLeftOverrides?.[index]);
      fuel = result.after;
      return result.stop;
    });
    return {slots,pit,pitSeconds:pit.reduce((sum,stop)=>sum+stop.total,0)};
  }
  const duration = raceDuration(config);
  let lower = 0, upper = duration;
  while (lower < upper) {
    const mid = Math.ceil((lower+upper)/2);
    if (mid + allocateBudget(mid).pitSeconds <= duration) lower = mid;
    else upper = mid - 1;
  }
  const {slots,pit,pitSeconds} = allocateBudget(lower);
  const budget = duration - pitSeconds;
  slots.at(-1).seconds += budget-lower;
  const stints = [];
  if (budget <= 0) return {stints};
  let elapsed = 0, startingFuel = Number(config.fuel);
  for (const [index,slot] of slots.entries()) {
    const {driver,seconds} = slot;
    const finish = elapsed + seconds;
    const stop = pit[index];
    const fuelOverride = config.fuelLeftOverrides?.[index];
    const {fuel,estimate,after} = fuelForStint(config,seconds,startingFuel,stop,fuelOverride);
    startingFuel = after;
    stints.push({driver,seconds,start:elapsed,finish,stop,fuel,estimate,fuelOverride,long:seconds > config.max * 60,low:fuel < config.reserve - 1e-8});
    elapsed = finish + (stop?.total ?? 0);
  }
  return {stints};
}
function stopEligibility(entry,exit,drive,penalty,settings,counts={short:0,long:0}) {
  if (!Number.isFinite(entry) || !Number.isFinite(exit) || exit < entry) return 'open';
  if (penalty) return 'penalty';
  if (!Number.isFinite(drive)) return 'unknown';
  if (drive < minimumStint(settings) || drive > Number(settings.max)*60) return 'outside';
  const durationKind = stopKindByTime(exit-entry);
  if (durationKind === 'other') return 'other';
  if (durationKind === 'long' && counts.long < Number(settings.longCount)) return 'long';
  if (counts.short < Number(settings.shortCount)) return 'short';
  return 'extra';
}
function countsMandatory(kind) { return kind === 'short' || kind === 'long'; }

function driverContinues(pit) {
  return Boolean(pit.stopAndGo || pit.before && pit.after && pit.before === pit.after);
}
function creditPitVisits(visits,settings,initialStart=0) {
  const counts = {short:0,long:0};
  let driverStart = initialStart;
  return visits.map(pit=>{
    const drive = pit.entry-driverStart;
    const kind = stopEligibility(pit.entry,pit.exit,drive,pit.stopAndGo,settings,counts);
    const continues = driverContinues(pit);
    const visit = {...pit,drive,kind,continues,driverStart};
    if (countsMandatory(kind)) counts[kind]++;
    if (Number.isFinite(pit.exit) && !continues) driverStart = pit.exit;
    return visit;
  });
}
function ownPitCredits(timing,edits,settings) {
  let segmentStart, initialStart;
  const drivers = driversOf(settings);
  const numberOfRows = Math.max(timing.stints.length,...Object.keys(edits).filter(id=>/^\d+$/.test(id)).map(Number),0);
  const rows = Array.from({length:numberOfRows},(_,index)=>{
    const stint = timing.stints[index], correction = edits[index+1];
    if (correction?.hiddenStint) return null;
    return {index,...stint,driver:stint?.driver ?? drivers[stint?.driverIndex],...correction};
  }).filter(Boolean);
  const visits = rows.flatMap((row,index)=>{
    const start = segmentStart ?? row.start;
    if (initialStart == null && Number.isFinite(start)) initialStart = start;
    if (!Number.isFinite(row.entry) || row.entry > timing.elapsed) return [];
    const exit = Number.isFinite(row.exit) && row.exit >= row.entry && row.exit <= timing.elapsed ? row.exit : null;
    if (exit != null) segmentStart = exit;
    return [{entry:row.entry,exit,segmentStart:start,rowId:String(row.index+1),before:row.driver,
      after:rows[index+1]?.driver,stopAndGo:row.stopAndGo}];
  });
  return creditPitVisits(visits,settings,initialStart ?? 0);
}
function proposeRemainingStrategy(settings,reference,history) {
  const {stopsUsed,short,long,start,elapsed,currentEntry,startingFuel,currentFuel,carried=0} = history;
  const owed = {short:Number(settings.shortCount)-short,long:Number(settings.longCount)-long};
  const remaining = owed.short+owed.long;
  const duration = raceDuration(settings);
  const failure = message => ({rows:[],message});
  if (elapsed >= duration && currentEntry == null) return failure('Race duration reached.');
  if (owed.short < 0 || owed.long < 0 || stopsUsed+remaining > 15) {
    return failure('No proposal within 15 stops. Check the completed stop count and short/long split.');
  }
  const burn = fuelUsed(settings,1);
  const target = Number(settings.fuel);
  const driving = Math.max(0,(currentEntry ?? elapsed)-start);
  const minStint = Math.max(minimumStint(settings),Math.ceil(Number(settings.pace)));
  if (currentEntry != null && driving+carried < minStint) {
    return failure('Pit entry was before the '+settings.min+' min stint minimum. Replanning resumes after pit exit.');
  }
  const measured = currentFuel ?? startingFuel-burn*driving;
  // Fuel sets the refuelling time, never the stint length.
  const fullCap = Math.floor(Number(settings.max)*60);
  const firstCap = Math.floor(Number(settings.max)*60-carried);
  const minimum = [currentEntry == null ? Math.max(Math.ceil(driving),minStint-carried) : Math.round(driving),
    ...Array(remaining).fill(minStint)];
  // With no stop left, the current stint is the last one.
  if (remaining) minimum[remaining] = Math.max(1,Math.ceil(Number(settings.pace)));
  else if (currentEntry == null) minimum[0] = Math.max(1,Math.ceil(driving));
  const maximum = [currentEntry == null ? firstCap : Math.min(firstCap,Math.round(driving)),
    ...Array(remaining).fill(fullCap)];
  if (minimum.some((value,index)=>value > maximum[index])) {
    return failure('No proposal within the minimum/maximum stint limits.');
  }
  const counts = {short,long};
  const selected = {short:0,long:0};
  const service = reference.flatMap(stint => {
    const {stop} = stint;
    if (!stop || counts[stop.kind]-- > 0 || selected[stop.kind] >= owed[stop.kind]) return [];
    selected[stop.kind]++;
    return [{kind:stop.kind,tyres:stop.tyres,brakes:stop.brakes,extra:stop.extra}];
  });
  const missingShort = owed.short-selected.short;
  const missingLong = owed.long-selected.long;
  const missing = missingShort+missingLong;
  for (let index=1;index<=missing;index++) {
    const isLong = Math.floor(index*missingLong/missing) > Math.floor((index-1)*missingLong/missing);
    service.push({kind:isLong ? 'long' : 'short'});
  }
  if (currentEntry != null && elapsed-currentEntry >= longMinimum && service[0]?.kind === 'short') {
    const longIndex = service.findIndex(stop=>stop.kind === 'long');
    if (longIndex > 0) service.unshift(...service.splice(longIndex,1));
  }
  const shortMinimumTime = Math.max(shortMinimum+1,Number(settings.short));
  const longMinimumTime = Math.max(longMinimum,Number(settings.long));
  const fleet = driversOf(settings);
  const minDrive = minimum.reduce((sum,time)=>sum+time,0);
  // Stints aim for the target. An empty target means the maximum.
  const goal = Math.min(fullCap,Math.max(minStint,Math.floor(Number(settings.target)*60) || fullCap));
  const capped = cap => maximum.map((value,index)=>Math.min(value,Math.max(minimum[index],index ? cap : cap-carried)));
  let limits = maximum;

  // Each stint in turn runs up to its limit while the later minimums allow, so the cut lands on the end of the race.
  function build(total) {
    let left = total, at = start;
    const rows = [];
    let invalid = false;
    for (let index=0;index<minimum.length;index++) {
      const restMin = minimum.slice(index+1).reduce((sum,time)=>sum+time,0);
      const seconds = Math.max(minimum[index],Math.min(limits[index],left-restMin));
      left -= seconds;
      const finish = index === 0 && currentEntry != null ? currentEntry : at+seconds;
      const fuel = index ? target-burn*seconds : measured-burn*(seconds-driving);
      let stop = service[index] ? stopBudget(settings,service[index],Math.min(target,Math.max(0,target-fuel))) : null;
      if (stop) {
        const minimumTime = stop.kind === 'long' ? longMinimumTime : shortMinimumTime;
        const occupied = index === 0 && currentEntry != null ? elapsed-currentEntry : 0;
        stop = {...stop,total:Math.max(stop.total,minimumTime,occupied)};
        if (stop.kind === 'short' && stop.total >= longMinimum && service.slice(index+1).some(later=>later.kind === 'long')) invalid = true;
      }
      const driver = fleet[(history.index+index)%fleet.length];
      rows.push({driver,start:at,finish,seconds:finish-at,stop,fuel});
      at = finish+(stop?.total ?? 0);
    }
    return {rows,finish:at,invalid};
  }

  const impossible = 'No proposal fits the remaining mandatory stops and stint limits.';
  const longest = cap => {
    limits = capped(cap);
    return limits.reduce((sum,time)=>sum+time,0);
  };
  if (build(minDrive).finish > duration || build(longest(fullCap)).finish < duration) return failure(impossible);
  // A target too short to reach the end of the race is raised just enough.
  let cap = goal, capHigh = fullCap;
  while (cap < capHigh) {
    const mid = Math.floor((cap+capHigh)/2);
    if (build(longest(mid)).finish >= duration) capHigh = mid;
    else cap = mid+1;
  }
  const raised = cap > goal ? Math.ceil(cap/6)/10 : null;
  let low = minDrive, high = longest(cap);
  while (low < high) {
    const mid = Math.ceil((low+high)/2);
    if (build(mid).finish <= duration) low = mid;
    else high = mid-1;
  }
  const result = build(low);
  if (result.invalid) return failure(impossible);
  const gap = duration-result.finish;
  if (gap > 0) {
    const row = result.rows.find(stint=>stint.stop &&
      (stint.stop.kind === 'long' || stint.stop.total+gap < longMinimum ||
        !result.rows.slice(result.rows.indexOf(stint)+1).some(later=>later.stop?.kind === 'long')));
    if (!row) return failure(impossible);
    row.stop.total += gap;
    for (const later of result.rows.slice(result.rows.indexOf(row)+1)) {
      later.start += gap;
      later.finish += gap;
    }
  }
  return {rows:result.rows,raised,message:'Proposed · '+owed.short+' short and '+owed.long+
    ' long stops remaining · '+(raised ? 'target stint raised to '+raised+' min · ' : '')+(stopsUsed+remaining)+' mandatory stops total.'};
}

function actualProjection(timing,edits,reference,settings) {
  const rows = timing.stints;
  const credits = new Map(ownPitCredits(timing,edits,settings).map(visit=>[visit.rowId,visit]));
  const states = {short:0,long:0,stopsUsed:0,start:0,index:0,startingFuel:Number(settings.fuel)};
  let driverStart = null;
  const history = new Map();
  const length = Math.max(rows.length,...Object.keys(edits).filter(id=>/^\d+$/.test(id)).map(Number),0);
  for (let index=0;index<length;index++) {
    const stint = rows[index];
    const correction = edits[index+1] ?? {};
    if (correction.hiddenStint) continue;
    const start = history.size ? states.start : correction.start ?? stint?.start ?? states.start;
    const {entry,exit,tank,fuelAdded,drive} = {...stint,...correction};
    if (Number.isFinite(entry) && Number.isFinite(exit) && exit >= entry && exit <= timing.elapsed) {
      const seconds = Number.isFinite(start) ? entry-start : drive;
      const credited = credits.get(String(index+1));
      const kind = credited?.kind;
      driverStart = credited?.continues ? credited.driverStart : exit;
      if (countsMandatory(kind)) {
        states[kind]++;
        states.stopsUsed++;
      }
      if (kind === 'outside' && entry < raceDuration(settings)) states.pastMinimum = true;
      const estimatedTank = tank ?? Math.max(0,states.startingFuel-fuelUsed(settings,seconds));
      states.startingFuel = Number.isFinite(fuelAdded) ? Math.min(35,estimatedTank+fuelAdded)
        : correction.stopAndGo ? estimatedTank : Number(settings.fuel);
      states.start = exit;
      states.index = index+1;
      history.set(index,kind);
    }
  }
  const current = rows[states.index];
  const correction = edits[states.index+1] ?? {};
  const elapsed = Number.isFinite(current?.start) || history.size || correction.manualStint ? timing.elapsed : 0;
  const markedEntry = correction.entry ?? current?.entry;
  const currentEntry = Number.isFinite(markedEntry) && markedEntry <= elapsed ? markedEntry : null;
  const start = history.size ? states.start : correction.start ?? current?.start ?? states.start;
  const laps = correction.laps;
  const currentFuel = correction.tank ?? (Number.isFinite(laps)
    ? Math.max(0,states.startingFuel-laps*fuelUsed(settings,Number(settings.pace))) : null);
  const result = correction.stopAndGo && Number.isFinite(currentEntry)
    ? {rows:[],message:'Stop-and-go in progress. The remaining proposal resumes after pit exit.'}
    : proposeRemainingStrategy(settings,reference,{...states,start,elapsed,currentEntry,currentFuel,carried:Math.max(0,start-(driverStart ?? start))});
  return {...result,index:states.index,start,elapsed,currentEntry,startingFuel:states.startingFuel,
    currentFuel,short:states.short,long:states.long,credits,driverStart:driverStart ?? start};
}
function remainingStopPlan(plan,index,owed,kind) {
  const counts = {...owed};
  const stops = [];
  if (kind && counts[kind] > 0) {
    const candidate = plan[index]?.stop;
    stops.push(candidate?.kind === kind ? candidate : {kind});
    counts[kind]--;
  }
  for (const stint of plan.slice(index)) {
    if (stint?.stop && counts[stint.stop.kind] > 0) {
      stops.push(stint.stop);
      counts[stint.stop.kind]--;
    }
  }
  for (const name of ['short','long']) {
    while (counts[name]-- > 0) stops.push({kind:name});
  }
  return stops;
}
function pitInWindow(settings,start,fuelAt,maximumDrive,stops,recordedSeconds,carried=0) {
  const duration = raceDuration(settings);
  const targetFuel = Number(settings.fuel);
  const refill = litres => Math.min(targetFuel,Math.max(0,litres));
  const fullStint = Number(settings.max)*60;
  const minimumDrive = minimumStint(settings);
  if (!stops.length || maximumDrive < Math.max(0,minimumDrive-carried) || fullStint < minimumDrive) return null;
  const [next,...later] = stops;
  const stopTime = drive => recordedSeconds ?? stopBudget(settings,next,refill(targetFuel-fuelAt(drive))).total;
  const minFuel = refill(fuelUsed(settings,minimumDrive));
  const minimumAfter = later.reduce((sum,stop)=>sum+minimumDrive+stopBudget(settings,stop,minFuel).total,lastStintMinimum(settings));
  const maximumAfter = later.reduce((sum,stop)=>
    sum+fullStint+stopBudget(settings,stop,refill(fuelUsed(settings,fullStint))).total,fullStint);
  const total = drive => start+drive+stopTime(drive);
  const firstPossible = Math.ceil(start+Math.max(0,minimumDrive-carried));
  const lastPossible = Math.floor(start+maximumDrive);
  if (firstPossible > lastPossible || total(firstPossible-start)+minimumAfter > duration ||
      total(lastPossible-start)+maximumAfter < duration) return null;
  let low = firstPossible, high = lastPossible;
  while (low < high) {
    const middle = Math.floor((low+high)/2);
    if (total(middle-start)+maximumAfter >= duration) high = middle;
    else low = middle+1;
  }
  const earliest = low;
  high = lastPossible;
  if (total(earliest-start)+minimumAfter > duration) return null;
  while (low < high) {
    const middle = Math.ceil((low+high)/2);
    if (total(middle-start)+minimumAfter <= duration) low = middle;
    else high = middle-1;
  }
  return {earliest,latest:low};
}

function currentPitWindow(settings,proposal,inPits) {
  const owed = {short:Number(settings.shortCount)-proposal.short,long:Number(settings.longCount)-proposal.long};
  const planned = proposal.rows[0];
  const kind = planned?.stop && owed[planned.stop.kind] > 0 ? planned.stop.kind
    : owed.short > 0 ? 'short' : owed.long > 0 ? 'long' : '';
  const burn = fuelUsed(settings,1);
  const windowStart = proposal.start;
  const empty = {earliest:null,latest:null,kind,inPit:Boolean(inPits) || proposal.currentEntry != null};
  if (!Number.isFinite(windowStart) || !kind) return empty;
  const schedule = [...Array(proposal.index),...proposal.rows];
  const stops = remainingStopPlan(schedule,proposal.index,owed,kind);
  const driveEnd = proposal.currentEntry ?? proposal.elapsed;
  const measured = Number.isFinite(proposal.currentFuel) && Number.isFinite(driveEnd);
  const tankReference = measured ? driveEnd-windowStart : 0;
  const anchor = measured ? proposal.currentFuel : proposal.startingFuel;
  const fuelAt = seconds => anchor-burn*(seconds-tankReference);
  const carried = Math.max(0,windowStart-proposal.driverStart);
  const driveCap = Number(settings.max)*60-carried;
  const window = stops.length ? pitInWindow(settings,windowStart,fuelAt,driveCap,stops,null,carried) : null;
  return {...empty,earliest:window?.earliest ?? null,latest:window?.latest ?? null};
}

function calculateAlternateStint(settings,stint,startingFuel=Number(settings.fuel)) {
  const seconds = Math.max(0,stint.finish-stint.start);
  const raw = stint.stop;
  const service = raw?.service ?? '';
  const stop = raw ? {...raw,tyres:Boolean(raw.tyres ?? /tyres/i.test(service)),
    brakes:Boolean(raw.brakes ?? /brake/i.test(service))} : null;
  const fuel = fuelForStint(settings,seconds,startingFuel,stop,stint.fuelOverride);
  if (fuel.stop && Number.isFinite(stint.pitSeconds)) fuel.stop.total = stint.pitSeconds;
  return {...stint,...fuel,seconds,long:seconds > settings.max*60,low:fuel.fuel < settings.reserve-1e-8};
}

/* Each alternative plan has its own target stint time. Without one, stints aim for the maximum. */
function planTarget(alternate) {
  return alternate?.targets?.[alternate.view] ?? '';
}
function referencePlan(settings,stops,alternate) {
  const alternative = alternate?.plans?.[alternate.view] ?? (alternate?.view === 'alternate' ? alternate.stints : null);
  if (Array.isArray(alternative)) {
    let tank = Number(settings.fuel), previousExit;
    return alternative.map(stint => {
      const row = calculateAlternateStint(settings,{...stint,start:previousExit ?? stint.start},tank);
      tank = row.after;
      previousExit = row.stop ? row.finish+row.stop.total : undefined;
      return row;
    });
  }
  return simulate(settings,stops).stints;
}

function stopClass(stint) {
  const kind = stint?.stop?.kind;
  return kind === 'short' || kind === 'long' ? kind : '';
}
function stopService(stop) {
  if (!stop) return [];
  return [
    stop.tyres ? 'Tyres' : '',
    stop.brakes ? 'Brake pads' : '',
    Number(stop.extra) > 0 ? 'Extra' : '',
  ].filter(Boolean);
}
function plannedPitCountdown(settings, stint, timing, inPits, pace, pitTarget) {
  if (Number(timing?.elapsed) >= raceDuration(settings) || !stint?.stop || !Number.isFinite(stint.seconds)) return null;
  const elapsed = Number(timing?.elapsed) || 0;
  const actual = timing?.stints?.at?.(-1) || timing?.stints?.[timing.stints.length - 1];
  if (inPits) {
    const entry = Number(actual?.entry);
    if (!Number.isFinite(entry) || !Number.isFinite(pitTarget)) return null;
    const timeLeft = pitTarget - (elapsed - entry);
    return {state:timeLeft < 0 ? 'overdue' : 'exit', timeLeft, lapsLeft:null, target:entry + pitTarget};
  }
  const started = Number(actual?.start);
  if (!Number.isFinite(started)) return null;
  const target = started + stint.seconds;
  const timeLeft = target - elapsed;
  return {
    state:timeLeft < 0 ? 'overdue' : 'pit', timeLeft,
    lapsLeft:Math.max(0, Math.floor(timeLeft / pace)), target,
  };
}
/* The live race can be longer or shorter than planned, when an engineer has set the remaining time.
   The saved plan stays the reference. */
function liveSettings(settings,raceSeconds) {
  return Number.isFinite(raceSeconds) ? {...settings,hours:raceSeconds/3600} : settings;
}
/* The driver in the car: a manual choice for this stint first, then the feed. After a stop-and-go the same one continues. */
function driverOnCar(stints,edits={}) {
  let index = Math.max(0,stints.length-1);
  const current = {...stints[index],...edits[index+1]};
  const next = edits[index+2]?.driver;
  if (Number.isFinite(current.entry) && !current.stopAndGo && next) return next;
  while (index > 0 && edits[index]?.stopAndGo) index--;
  return edits[index+1]?.driver || stints[index]?.driver || '';
}
function nextPitCall({settings,stops,alternate,edits,timing,inPits,raceSeconds}) {
  const resolved = {...defaults,...(settings || {})};
  if (!driversOf(resolved).length) resolved.drivers = defaults.drivers;
  const planStops = Array.isArray(stops) && stops.length ? stops : newStops(resolved);
  const reference = referencePlan(resolved,planStops,alternate);
  resolved.target = planTarget(alternate);
  Object.assign(resolved,liveSettings(resolved,raceSeconds));
  const sessionEdits = edits && timing && edits[timing.session] || {};
  const proposal = actualProjection(
    {stints:timing?.stints || [],lapTimes:timing?.lapTimes || [],elapsed:Number(timing?.elapsed) || 0},
    sessionEdits,reference,resolved);
  const pace = Number(resolved.pace) || Number(defaults.pace);
  const currentStint = reference[proposal.index];
  const nextStint = reference[proposal.index + 1];
  const plan = {
    driver:nextStint?.driver || '',
    stint:currentStint ? proposal.index + 1 : null,
    nextStint:nextStint ? proposal.index + 2 : null,
    stopClass:stopClass(currentStint),
    nextClass:nextStint ? stopClass(nextStint) || 'finish' : '',
    service:stopService(currentStint?.stop),
    nextService:stopService(nextStint?.stop),
    shortDone:proposal.short, longDone:proposal.long,
    shortPlanned:Number(resolved.shortCount), longPlanned:Number(resolved.longCount),
    pitTarget:Number.isFinite(currentStint?.stop?.total) ? currentStint.stop.total : null,
    window:currentPitWindow(resolved,proposal,inPits),
  };
  const current = proposal.rows[0];
  if (inPits && sessionEdits[proposal.index+1]?.stopAndGo) {
    return {...plan,state:'none',message:proposal.message,timeLeft:null,lapsLeft:null,target:null};
  }
  if (!current?.stop) {
    if (proposal.short >= plan.shortPlanned && proposal.long >= plan.longPlanned) {
      return {...plan,state:'none',stopClass:'',nextClass:'',service:[],nextService:[],pitTarget:null,
        message:'Mandatory stops complete',timeLeft:null,lapsLeft:null,target:null};
    }
    const planned = plannedPitCountdown(resolved, currentStint, timing, inPits, pace, plan.pitTarget);
    if (planned) return {message:proposal.message || '', ...plan, ...planned};
    return {state:'none',message:proposal.message || 'No further stop',timeLeft:null,lapsLeft:null,target:null,...plan};
  }
  const elapsed = Number(timing?.elapsed) || 0;
  if (inPits) {
    const target = current.finish + (Number(current.stop.total) || 0);
    const timeLeft = target - elapsed;
    return {state:timeLeft < 0 ? 'overdue' : 'exit',message:'',timeLeft,lapsLeft:null,target,...plan};
  }
  const timeLeft = current.finish - elapsed;
  return {
    state:timeLeft < 0 ? 'overdue' : 'pit',message:'',timeLeft,
    lapsLeft:Math.floor(timeLeft / pace),target:current.finish,...plan,
  };
}

/* The last moment the car can pit: the maximum stint and the stops still owed both allow it.
   In the pits, or without a pit window, the pit call is kept as it is. */
function latestPitCall(call,elapsed) {
  const latest = call.window?.latest;
  if (!['pit','overdue'].includes(call.state) || !Number.isFinite(latest)) return {state:call.state,timeLeft:call.timeLeft,latest:false};
  const timeLeft = latest-elapsed;
  return {state:timeLeft < 0 ? 'overdue' : 'pit',timeLeft,latest:true};
}

/* Every stint of the race in order: driven ones as recorded, then the live proposal.
   Without a proposal the saved plan is followed from where the car is now.
   `planned` is the same stint in the saved plan, to compare with. */
function liveStints({settings,stops,alternate,edits,timing,raceSeconds}) {
  const resolved = {...defaults,...(settings || {})};
  if (!driversOf(resolved).length) resolved.drivers = defaults.drivers;
  const planStops = Array.isArray(stops) && stops.length ? stops : newStops(resolved);
  const reference = referencePlan(resolved,planStops,alternate);
  resolved.target = planTarget(alternate);
  const plannedAt = index => {
    const stint = reference[index];
    return stint ? {driver:stint.driver || '',start:stint.start,finish:stint.finish} : null;
  };
  const corrections = edits && timing && edits[timing.session] || {};
  const observed = timing?.stints || [];
  if (!observed.length && !Object.values(corrections).some(item=>item?.manualStint)) {
    return {live:false,proposed:false,rows:reference.map((stint,index)=>({number:index+1,driver:stint.driver || '',
      start:stint.start,finish:stint.finish,stop:stint.stop ?? null,state:'upcoming',planned:plannedAt(index)}))};
  }
  Object.assign(resolved,liveSettings(resolved,raceSeconds));
  const duration = raceDuration(resolved);
  const elapsed = Number(timing?.elapsed) || 0;
  const fleet = driversOf(resolved);
  const proposal = actualProjection({stints:observed,elapsed},corrections,reference,resolved);
  const driverAt = (index,fallback) => corrections[index+1]?.driver ?? observed[index]?.driver ??
    fleet[observed[index]?.driverIndex] ?? reference[index]?.driver ?? fallback ?? '';
  const rows = [];
  let previousExit = null, driverStintNumber, driverName;
  for (let index=0;index<proposal.index;index++) {
    const correction = corrections[index+1] ?? {};
    if (correction.hiddenStint) continue;
    const {start:seen,entry,exit} = {...observed[index],...correction};
    const start = previousExit ?? seen;
    if (![start,entry,exit].every(Number.isFinite) || exit < entry) continue;
    previousExit = exit;
    const credit = proposal.credits.get(String(index+1));
    driverStintNumber ??= index+1;
    driverName ??= driverAt(index);
    rows.push({number:index+1,driver:driverName,start,finish:entry,state:'done',planned:plannedAt(index),
      driverStintNumber,driverSeconds:credit?.drive ?? entry-start,
      stop:{kind:credit?.kind === 'extra' ? 'other' : credit?.kind ?? 'other',total:exit-entry}});
    if (!credit?.continues) {
      driverStintNumber = null;
      driverName = null;
    }
  }
  const entered = proposal.currentEntry;
  let ahead = proposal.rows;
  if (!ahead.length) {
    ahead = [];
    let at = proposal.start;
    for (let index=proposal.index;at<duration && ahead.length<40;index++) {
      const planned = reference[index];
      const pitting = !ahead.length && entered != null;
      const stop = planned?.stop ?? (pitting ? {kind:'short',total:Number(resolved.short)} : null);
      const due = pitting ? entered : stop ? Math.max(at+planned.seconds,ahead.length ? 0 : elapsed) : duration;
      const finish = Math.min(duration,due);
      const last = finish >= duration;
      const total = stop ? Math.max(Number(stop.total) || 0,pitting ? elapsed-entered : 0) : 0;
      ahead.push({driver:planned?.driver,start:at,finish,stop:last ? null : {...stop,total}});
      at = last ? duration : finish+total;
    }
  }
  ahead.forEach((row,offset)=>{
    const index = proposal.index+offset;
    rows.push({number:index+1,driver:(!offset && driverName) || driverAt(index,row.driver),start:row.start,
      finish:row.finish,stop:row.stop ?? null,planned:plannedAt(index),
      driverStintNumber:offset ? index+1 : driverStintNumber ?? index+1,
      driverSeconds:row.finish-(offset ? row.start : proposal.driverStart),
      state:offset ? 'upcoming' : elapsed >= duration ? 'done' : entered != null ? 'pit' : 'now'});
  });
  /* A stint that goes on after a pit visit without a driver change has several rows. Its count covers all of them:
     the warnings from Race Control, corrected by what an engineer added or removed. */
  const limits = new Map();
  const driven = rows.filter(row=>row.state !== 'upcoming');
  const addLimits = (row,count) => limits.set(row.driverStintNumber,(limits.get(row.driverStintNumber) ?? 0)+count);
  for (const row of driven) addLimits(row,Number(corrections[row.number]?.trackLimits) || 0);
  for (const time of timing?.limits ?? []) {
    const row = driven.findLast(item=>item.start <= time);
    if (row) addLimits(row,1);
  }
  for (const row of driven) row.trackLimits = Math.max(0,limits.get(row.driverStintNumber));
  return {live:true,proposed:proposal.rows.length > 0,rows};
}
/* When Race Control showed this car a track limits warning, as in "WARNING FLAG #33 - TRACK LIMITS". */
function trackLimitTimes(messages,car) {
  return (messages ?? []).filter(message=>/\bwarning flag\b.*\btrack limits?\b/i.test(message.text ?? '') &&
    (message.cars ?? [message.car]).includes(car) && Number.isFinite(message.time)).map(message=>message.time);
}
/* Track limits are counted per driver stint: a warning at 5, a drive-through at 6 and a 60 s stop and go at 10. */
function trackLimitStatus(count) {
  if (count >= 10) return {level:'penalty',text:'60 s stop and go penalty'};
  if (count >= 6) return {level:'penalty',text:'Drive-through penalty. 60 s stop and go at 10.'};
  if (count === 5) return {level:'warning',text:'Warning. The next one is a drive-through.'};
  return {level:'clear',text:'Warning at 5, drive-through at 6'};
}
function drivenSeconds(rows,driver,elapsed) {
  return rows.filter(row=>row.state !== 'upcoming' && String(row.driver).trim() === String(driver).trim())
    .reduce((sum,row)=>sum+Math.max(0,(row.state === 'now' ? elapsed : row.finish)-row.start),0);
}
/* What the saved plan expected this driver to have driven by now. */
function expectedSeconds(rows,driver,elapsed) {
  return rows.map(row=>row.planned).filter(stint=>stint && stint.driver.trim() === String(driver).trim())
    .reduce((sum,stint)=>sum+Math.max(0,Math.min(elapsed,stint.finish)-stint.start),0);
}

function currentDriverStint(timing,edits,settings) {
  const resolved = {...defaults,...settings};
  const corrected = {...timing.stints.at(-1),...edits[timing.stints.length]};
  const visits = ownPitCredits(timing,edits,resolved);
  const completed = visits.filter(pit=>Number.isFinite(pit.exit));
  const lastChange = completed.filter(pit=>!pit.continues).at(-1);
  const start = lastChange?.exit ?? visits[0]?.driverStart ?? corrected.start ?? 0;
  const open = visits.find(pit=>pit.exit == null);
  const end = open && !open.continues ? open.entry : timing.elapsed;
  return {start,end,visits};
}

const t3Proposal = {driverOnCar,trackLimitStatus,trackLimitTimes,stopAndGoConflict,currentDriverStint,nextPitCall,latestPitCall,liveStints,drivenSeconds,expectedSeconds,defaults,newStops,simulate,actualProjection,referencePlan};
if (typeof module !== 'undefined' && module.exports) module.exports = t3Proposal;
if (typeof window !== 'undefined') window.t3Proposal = t3Proposal;
