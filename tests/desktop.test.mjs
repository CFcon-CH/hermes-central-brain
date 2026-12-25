import test, { afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';

process.env.TZ = 'America/Los_Angeles';

const mocks = {
  '@hermes/plugin-sdk': `export const host = {state:{profile:'profile', connectionId:'backend'}, navigate:(url)=>globalThis.navigation=url, request:(...args)=>globalThis.gatewayRequest(...args)}, STATUSBAR_AREAS={right:'statusBar.right'}, pluginSettingsHref=(id,page)=>'/settings?tab=plugins&plugin='+id+(page?'&ppage='+page:''), Button='button', Input='input', Switch='switch', Badge='badge', Select='sdk-select', SelectTrigger='select-trigger', SelectValue='select-value', SelectContent='select-content', SelectItem='select-item', useValue=(atom)=>atom, Tip=(props)=>globalThis.sdkTip(props);`,
  react: `export const useEffect=(...args)=>globalThis.hooks.effect(...args), useRef=(...args)=>globalThis.hooks.ref(...args), useState=(...args)=>globalThis.hooks.state(...args);`,
  'react/jsx-runtime': `export const jsx=(type,props,key)=>({type,props,key}), jsxs=jsx;`,
};
registerHooks({ resolve(specifier, context, next) {
  if (specifier in mocks) return { url: 'data:text/javascript,' + encodeURIComponent(mocks[specifier]), shortCircuit: true };
  return next(specifier, context);
} });
const { default: plugin, Settings, Wizard, steps, change, emptyDraft, reasonText } = await import('../desktop/plugin.js');

globalThis.document = Object.assign(new EventTarget(), { hidden: false });
globalThis.window = { setTimeout() {}, clearTimeout() {} };
// Model the SDK Tip boundary. Radix supplies focus, Escape and the ARIA ID in Desktop.
globalThis.sdkTip = ({ children: trigger, open, onOpenChange, label, ...position }) => [
  { ...trigger, props: { ...trigger.props, 'aria-describedby': open ? 'sdk-tip' : undefined,
    onFocus: () => onOpenChange(true), onBlur: () => onOpenChange(false),
    onKeyDown: ({ key }) => { if (key === 'Escape') onOpenChange(false); } } },
  open && { type: 'div', props: { ...position, id: 'sdk-tip', role: 'tooltip', children: label } },
];
const mountedFixtures = new Set();
afterEach(() => {
  for (const unmount of mountedFixtures) unmount();
  delete globalThis.gatewayRequest;
});

test('registers a scoped native Settings page with no eager network calls', () => {
  const pages = [], items = [];
  plugin.register({ registerSettingsPage: (page) => pages.push(page), register: (item) => items.push(item) });
  assert.equal(pages.length, 1);
  assert.equal(pages[0].title, 'Central Brain');
  const scoped = pages[0].render();
  assert.equal(scoped.type(scoped.props).key, 'backend:profile');
  assert.deepEqual(items.map(({ id, area }) => [id, area]), [['brain', 'statusBar.right']]);
});

test('is on by default after install and describes itself in the plugin list', () => {
  assert.equal(plugin.defaultEnabled, undefined);
  assert.equal(plugin.description, 'Overview and setup for the shared Confluence memory.');
});

test('preselects the provisioned saved identity and loads saved space without Continue', async () => {
  const ui = fixture({ status: (selection) => selection ? {
    connection: 'connected', draft: 'named', account_name: 'Fixture account', defaults: { space_id: '1', space_key: 'OBS' },
  } : { connection: 'service_selection', identities: ['claude', 'codex'], identity_input: 'codex',
    site_input: 'https://example.atlassian.net' } });
  ui.draw();
  await flush();
  assert.equal(ui.find((el) => el.type === 'sdk-select').value, 'codex');
  assert.equal(ui.find((el) => el.type === 'select-trigger').id, 'central-brain-identity');
  assert.equal(ui.button('Use service account').variant, 'default');
  assert.deepEqual(ui.find((el) => el.props['aria-current'] === 'step').children, ['1. ', 'Connection']);
  await ui.click('Use service account');
  assert.equal(ui.calls.at(-1).path, '/setup/spaces?draft=named');
  assert.equal(ui.find((el) => el.props.type === 'radio').checked, true);
  assert.deepEqual(ui.find((el) => el.props['aria-current'] === 'step').children, ['2. ', 'Space']);
  await ui.click('Back');
  assert.equal(ui.find((el) => el.type === 'select-item' && el.props.value === 'codex').children, 'codex (Fixture account)');
});

test('switches and destination clear only incompatible inputs', () => {
  let draft = change(emptyDraft(), 'auto_write', true);
  draft = change(draft, 'writer', { provider: 'one', model: 'two' });
  draft = change(draft, 'nodes', { Operations: '42' });
  assert.ok(steps(draft).includes('Nodes'));
  assert.deepEqual(change(draft, 'space', { id: '52', key: 'KB' }).nodes, {});
  draft = change(draft, 'auto_write', false);
  assert.deepEqual(draft.writer, { provider: '', model: '' });
  assert.deepEqual(draft.nodes, {});
  assert.ok(!steps(draft).includes('Nodes'));
  const migration = { ...emptyDraft(), nodes: { Operations: '42' }, writer: { provider: 'one', model: 'two' } };
  assert.deepEqual(change(migration, 'recall', true).nodes, migration.nodes);
  assert.deepEqual(change(migration, 'recall', true).writer, migration.writer);
});

const flush = () => new Promise((resolve) => setImmediate(resolve));
const overview = { configured: true, connection: 'connected', account: { name: 'Fixture Service', type: 'Service account' },
  site: 'https://brain.example', verified_identity: 'codex',
  space: { name: 'Fixture', key: 'OBS', url: 'https://brain.example/wiki/spaces/OBS' },
  features: { recall: true, auto_write: false }, ranker: { provider: 'fixture', model: 'ranking' }, writer: null,
  managed_pages: { total: 0 }, observations: { total: 19 }, space_pages: { total: 200 } };

const activityTime = '2026-12-16T02:30:00Z';
const observation = { id: '42', title: 'Offline observation', created: '2026-12-15T12:30:00Z',
  modified: activityTime, url: 'https://example.com/wiki/pages/viewpage.action?pageId=42', managed: true };
const activeHistory = { status: 'available', recalls: [{ time: activityTime, status: 'hits', count: 1, hits: [observation] }],
  writes: [{ time: activityTime, source: 'mirror', result: 'written', reason: 'published', page_id: '42', url: observation.url }] };
const activityData = { connection: 'connected', managed_pages: { total: 1 }, history_binding: 'binding',
  observations: { total: 19, newest: activityTime, pages: [observation] }, history: activeHistory };
const localTime = new Intl.DateTimeFormat(undefined, {
  timeZone: 'America/Los_Angeles', dateStyle: 'medium', timeStyle: 'medium',
});

function brainButton(view) {
  return view.find((el) => el.type === 'button' && Object.hasOwn(el.props, 'data-connection'));
}

function chipFixture(activity) {
  let contribution;
  return fixture({ activity }, ({ ctx }) => {
    if (!contribution) plugin.register({ ...ctx, registerSettingsPage() {}, register: (item) => { contribution = item; } });
    return contribution.render();
  });
}

test('the SDK tip renders chip details above the bar and dismisses on mouse leave, blur and Escape', async () => {
  const chip = chipFixture(() => activityData);
  chip.draw();
  await flush();
  const tooltip = () => chip.draw().find(({ props }) => props.role === 'tooltip');
  const brain = () => brainButton(chip);
  const fallback = brain().title;
  assert.deepEqual(fallback.split('\n').slice(-2), [
    `Last activity: ${localTime.format(new Date(activityTime))}`, 'mirror: written (published)',
  ]);
  assert.equal(tooltip(), undefined);
  assert.equal(brain()['aria-describedby'], undefined);

  function assertOpen() {
    const tip = tooltip();
    assert.ok(tip, 'a visible SDK tooltip is rendered');
    assert.equal(tip.props.side, 'top');
    assert.equal(tip.props.boundary, 'viewport');
    assert.equal(brain()['aria-describedby'], tip.props.id);
    assert.equal(brain().title, undefined, 'no competing native tooltip while open');
    assert.deepEqual(tip.props.children.map(({ props }) => props.children), fallback.split('\n'));
    assert.equal(tip.props['aria-label'], fallback.split('\n').join('; '));
  }

  brain().onMouseEnter();
  assertOpen();
  brain().onMouseLeave();
  assert.equal(tooltip(), undefined);
  assert.equal(brain().title, fallback);

  brain().onFocus();
  assertOpen();
  brain().onBlur();
  assert.equal(tooltip(), undefined);

  brain().onFocus();
  assertOpen();
  brain().onKeyDown({ key: 'Escape' });
  assert.equal(tooltip(), undefined);
  assert.equal(brain()['aria-describedby'], undefined);
});

function hoverBrainTip(chip) {
  brainButton(chip).onMouseEnter();
  return chip.find(({ props }) => props.role === 'tooltip').children.map(({ props }) => props.children);
}

test('a recorded recall does not obscure an empty write history in the visible tip', async () => {
  const chip = chipFixture(() => ({ ...activityData, observations: { total: null, newest: null },
    history: { status: 'available', recalls: [{ time: activityTime, status: 'skipped', reason: 'trivial', hits: [] }], writes: [] } }));
  chip.draw();
  await flush();
  assert.deepEqual(hoverBrainTip(chip), ['Connection: Connected', 'Pages written: 1', 'Observation pages: Not loaded',
    'Newest observation: Not loaded', `Last recall: ${localTime.format(new Date(activityTime))} · skipped (trivial)`,
    'Last activity: No writes since setup']);
});

test('recall and write receipts use the same friendly text in the tooltip and Recent activity', async () => {
  for (const [status, reason, summary] of [
    ['no_match', undefined, 'no matching pages'],
    ['unavailable', 'timeout', 'unavailable (timeout)'],
    ['unavailable', undefined, 'unavailable'],
  ]) {
    const data = { ...activityData, history: { status: 'available',
      recalls: [{ time: activityTime, status, reason, hits: [] }],
      writes: [{ time: activityTime, source: 'auto_observe', result: 'skipped', reason: 'brief_missing' },
        { time: activityTime, source: 'auto_observe', result: 'skipped', reason: 'privacy_skip' },
        { time: activityTime, source: 'mirror', result: 'skipped', reason: 'brief_missing' }] } };
    const time = localTime.format(new Date(activityTime));
    const recall = `${time} · ${summary}`;
    const write = 'auto_observe: nothing saved (no findings in reply)';
    const chip = chipFixture(() => data);
    const ui = fixture({ overview: () => overview, activity: () => data }, Settings);
    chip.draw();
    ui.draw();
    await flush();
    ui.draw();
    await flush();
    const lines = hoverBrainTip(chip);
    assert.ok(lines.includes(`Last recall: ${recall}`), lines.join('\n'));
    assert.deepEqual(lines.slice(-2), [`Last activity: ${time}`, write]);
    const rows = ui.draw().filter((entry) => entry.type === 'li').map(({ props }) => props.children[0]);
    assert.deepEqual(rows.slice(0, 4), [recall, `${time} · ${write}`, `${time} · auto_observe: skipped (held back by the privacy filter)`,
      `${time} · mirror: skipped (no findings in reply)`]);
    chip.unmount();
    ui.unmount();
  }
});

function assertBrainDot(button, color) {
  const [dot] = button.children;
  assert.equal(dot.type, 'span');
  assert.equal(dot.props['aria-hidden'], true);
  const { display, width, height, borderRadius, backgroundColor } = dot.props.style;
  assert.equal(display, 'inline-block');
  assert.ok(width > 0 && width === height);
  assert.equal(borderRadius, '50%');
  assert.equal(backgroundColor, color);
}

test('the status chip shows connection and activity, opens the setup page, and fetches no artwork', async () => {
  const rpc = [];
  globalThis.gatewayRequest = async (...args) => { rpc.push(args); return activeHistory; };
  const chip = chipFixture(() => ({ ...activityData, history: { status: 'unavailable' } }));
  chip.draw();
  await flush();
  const brain = brainButton(chip);
  assert.equal(brain['data-connection'], 'connected');
  const shownTime = localTime.format(new Date(activityTime));
  assert.equal(new Date(activityTime).getDate(), 15);
  assertBrainDot(brain, 'var(--ui-success)');
  assert.equal(brain.children[1], 'Brain 1 · 19');
  assert.equal(brain['aria-label'], 'Brain, Connected, Pages written: 1, Observation pages: 19');
  for (const detail of ['Connected', 'Pages written: 1', 'Observation pages: 19', `Newest observation: ${shownTime}`,
    `Last recall: ${shownTime}`, `Last activity: ${shownTime}`,
    '1 hit', 'written', 'published']) assert.ok(brain.title.includes(detail), detail);
  assert.ok(!brain.title.includes(activityTime));
  brain.onClick();
  assert.equal(globalThis.navigation, '/settings?tab=plugins&plugin=central-brain&ppage=setup');
  assert.deepEqual(chip.activityCalls.map(({ path }) => path), ['/setup/activity']);
  assert.deepEqual(chip.headerCalls, []);
  assert.deepEqual(rpc, [['plugin.central-brain.activity', { binding: 'binding' }, 10_000]]);
  chip.unmount();
});

const saved = { time: activityTime, page_id: '42', url: observation.url };
const saveError = { time: activityTime, reason: 'incomplete_search' };
const shown = localTime.format(new Date(activityTime));
const nothing = { overdue: [], declined: [], held: null, left_out: null, old: null };
const leftOut = '1 der letzten 10 Einträge: unklar';
const held = '2 angehalten, Auto-Observe ist aus (Profil default, seit 24.12.2026). Beim Wiedereinschalten werden sie gesendet.';
const stuck = (count) => Array.from({ length: count }, (_, index) => ({ card: `t_${index}`, findings: 1, reason: 'card_closed', since: activityTime }));
for (const [state, delivery, connection, color, lines] of [
  ['ok', { state: 'ok', waiting: 0, last_success: saved, last_failure: null, ...nothing,
    declined: [{ card: 't_9', reason: 'declined_not_durable', time: activityTime }], old: '4 ohne Ergebnis' }, 'Connected', 'var(--ui-success)',
    [`Last saved: ${shown}`, 'Last save error: None recorded', 'Waiting to be saved: 0',
      'Declined: t_9 (the brain judged it not durable)', 'Altbestand: 4 ohne Ergebnis']],
  ['waiting', { state: 'waiting', waiting: 2, last_success: saved, last_failure: saveError, ...nothing, held, left_out: leftOut, old: '1 ohne Ergebnis' },
    'Connected', 'var(--ui-success)',
    [`Last saved: ${shown}`, `Last save error: ${shown} · Confluence returned an incomplete page list (incomplete_search)`,
      'Waiting to be saved: 2', `On hold: ${held}`, `Left out: ${leftOut}`, 'Altbestand: 1 ohne Ergebnis']],
  ['failing', { state: 'failing', waiting: 57, last_success: null, last_failure: saveError, ...nothing, overdue: stuck(12) },
    'Connected, but saving fails', 'var(--ui-red)',
    ['Last saved: Nothing recorded yet', `Last save error: ${shown} · Confluence returned an incomplete page list (incomplete_search)`,
      'Waiting to be saved: 57', `Overdue: ${stuck(10).map(({ card }) => `${card} (the card was closed without a saved result)`).join(', ')}, 2 more`]],
  ['unproven', { state: 'unproven', waiting: 0, last_success: null, last_failure: null, ...nothing }, 'Connected, saving not proven yet',
    'var(--ui-status-warning, #d97706)', ['Last saved: Nothing recorded yet', 'Last save error: None recorded', 'Waiting to be saved: 0']],
  ['unknown', { state: 'unknown', waiting: null, last_success: null, last_failure: null, ...nothing }, 'Connected, saving status unavailable',
    'var(--ui-status-warning, #d97706)', ['Saving status: Unavailable']],
  ['unknown', { state: 'unknown', waiting: 1, last_success: saved, last_failure: null, ...nothing, old: 'Board fehlt oder ist nicht lesbar: second' },
    'Connected, saving status unavailable', 'var(--ui-status-warning, #d97706)',
    [`Last saved: ${shown}`, 'Last save error: None recorded', 'Waiting to be saved: 1', 'Altbestand: Board fehlt oder ist nicht lesbar: second']],
]) {
  test(`a connection whose saving state is ${state} with ${delivery.waiting} waiting is shown as such in the chip and on the page`, async () => {
    const data = { ...activityData, delivery };
    const chip = chipFixture(() => data);
    chip.draw();
    await flush();
    assertBrainDot(brainButton(chip), color);
    assert.ok(brainButton(chip)['aria-label'].startsWith(`Brain, ${connection}, Pages written`));
    assert.deepEqual(hoverBrainTip(chip).slice(0, 1 + lines.length), [`Connection: ${connection}`, ...lines]);
    chip.unmount();
    const ui = fixture({ overview: () => ({ ...overview, delivery }), activity: () => data }, Settings);
    ui.draw();
    await flush();
    ui.draw();
    await flush();
    const badge = ui.find((el) => el.type === 'badge' && el.props.children === connection);
    assert.equal(badge.variant, { ok: 'success', waiting: 'success', failing: 'destructive' }[state] ?? 'muted');
    const notice = (start) => ui.draw().some(({ props }) => typeof props.children === 'string' && props.children.startsWith(start));
    assert.equal(notice('Some observations are not saved yet.'), state === 'failing');
    if (delivery.waiting !== null) assert.equal(ui.row('Waiting to be saved'), delivery.waiting);
    ui.unmount();
  });
}

test('the page follows the minute poll when saving starts to fail after the page was opened', async () => {
  const fine = { state: 'ok', waiting: 0, last_success: saved, last_failure: null };
  const ui = fixture({ overview: () => ({ ...overview, delivery: fine }),
    activity: () => ({ ...activityData, delivery: { ...fine, state: 'failing', waiting: 1, last_failure: saveError } }) }, Settings);
  ui.draw();
  await flush();
  ui.draw();
  await flush();
  ui.text('Connected, but saving fails');
});

test('waiting observations stay visible while Confluence is unreachable', async () => {
  const chip = chipFixture(() => ({ connection: 'error', reason: 'confluence_unavailable', history: { status: 'unavailable' },
    delivery: { state: 'failing', waiting: 4, last_success: saved, last_failure: saveError } }));
  chip.draw();
  await flush();
  const lines = hoverBrainTip(chip);
  assert.equal(lines[0], 'Connection: Unavailable');
  assert.ok(lines.includes('Waiting to be saved: 4'));
  assertBrainDot(brainButton(chip), 'var(--ui-red)');
});

test('every reason a turn can end with is shown in words', () => {
  for (const code of ['brief_missing', 'no_finding', 'trivial_turn', 'user_opt_out', 'privacy_skip', 'echo_skip', 'brief_invalid',
    'input_unchecked', 'outbox_unavailable', 'duplicate_or_queue_full', 'expired', 'handoff_deferred', 'handoff_unavailable',
    'kanban_created', 'incomplete_search', 'inventory_limit_reached', 'token_unavailable', 'brain_publication_paused', 'read_unavailable',
    'timeout', 'not_attempted', 'declined_not_durable', 'declined_out_of_scope', 'board_unread', 'brain_gone', 'agent_message']) {
    assert.match(reasonText(code), /^[A-Za-z].* .*[a-z]$/, code);
    assert.ok(!reasonText(code).includes('_'), code);
  }
  assert.equal(reasonText('something_new'), 'something_new');
  assert.equal(reasonText('constructor'), 'constructor');
});

test('the status chip compacts large counts and warns when a connected count is not loaded', async () => {
  globalThis.gatewayRequest = async () => activeHistory;
  for (const [written, observations, label, fullCounts, color] of [
    [4, 8900, '4 · 8.9k', [4, 8900], 'var(--ui-success)'],
    [0, 1200000, '0 · 1.2M', [0, 1200000], 'var(--ui-success)'],
    [undefined, 19, '? · 19', ['Not loaded', 19], 'var(--ui-status-warning, #d97706)'],
    [1, null, '1 · ?', [1, 'Not loaded'], 'var(--ui-status-warning, #d97706)'],
    [-1, 19, '? · 19', ['Not loaded', 19], 'var(--ui-status-warning, #d97706)'],
  ]) {
    const chip = chipFixture(() => ({ ...activityData, managed_pages: { total: written },
      observations: { ...activityData.observations, total: observations } }));
    chip.draw();
    await flush();
    const brain = brainButton(chip);
    assert.equal(brain['data-connection'], 'connected');
    assert.equal(brain.children[1], `Brain ${label}`);
    const details = [`Pages written: ${fullCounts[0]}`, `Observation pages: ${fullCounts[1]}`];
    assert.equal(brain['aria-label'], `Brain, Connected, ${details.join(', ')}`);
    assertBrainDot(brain, color);
    for (const detail of details) assert.ok(brain.title.includes(detail));
    chip.unmount();
  }
});

test('overview displays three activity lists, links via the OS, and distinguishes missing history', async () => {
  const open = [];
  let rpcLoads = 0;
  globalThis.gatewayRequest = async () => { rpcLoads++; throw new Error('fixture authority unavailable'); };
  const ui = fixture({ overview: () => overview, activity: () => activityData }, Settings,
    { openExternal: async (url) => open.push(url) });
  ui.draw();
  await flush();
  ui.draw();
  await flush();
  for (const label of ['Recent activity', 'Recent recalls', 'Recent writes', 'Recent observation pages', 'by Central Brain']) ui.text(label);
  const modified = localTime.format(new Date(observation.modified));
  const created = localTime.format(new Date(observation.created));
  ui.text(`Page 42 · Created ${created} · Modified ${modified}`);
  const activityRows = ui.draw().filter((el) => el.type === 'li').map(({ props }) => props.children[0]);
  assert.ok(activityRows.includes(`${modified} · 1 hit`));
  assert.ok(activityRows.includes(`${modified} · mirror: written (published)`));
  const link = ui.find((el) => el.type === 'a' && el.props.children === 'Offline observation');
  await link.onClick({ preventDefault() {} });
  assert.deepEqual(open, [observation.url]);
  ui.unmount();

  for (const [history, label] of [
    [{ status: 'unavailable' }, 'Gateway activity is unavailable'],
    [{ status: 'available', recalls: [], writes: [] }, 'No activity recorded'],
    [{ status: 'available', recalls: [], writes: [], no_activity_since_setup: true }, 'No activity recorded since setup'],
  ]) {
    const view = fixture({ overview: () => overview, activity: () => ({ ...activityData, history }) }, Settings);
    view.draw();
    await flush();
    view.draw();
    await flush();
    view.text(label);
    view.unmount();
  }
  assert.equal(rpcLoads, 1, 'only an unavailable route result should trigger RPC');
});

for (const [scenario, error, notStarted] of [
  ['the method-not-found code alone', { code: -32601 }, true],
  ['a message-only Electron rejection', new Error("Error invoking remote method 'hermes:rpc': Error: Method not found"), true],
  ['the code in the message alone', new Error('RPC error -32601'), true],
  ['an unknown-method message alone', new Error('Unknown method: plugin.central-brain.activity'), true],
  ['a gateway transport failure', new Error('Gateway disconnected'), false],
  ['another RPC error', Object.assign(new Error('Activity authorization failed'), { code: 4001 }), false],
  ['a rejection without an error value', undefined, false],
]) {
  test(`${scenario} shows the correct history state without changing the inventory`, async () => {
    const notStartedMessage = 'No agent turn since the gateway started';
    const tooltip = notStarted ? notStartedMessage : 'Unavailable';
    const message = notStarted ? notStartedMessage : 'Gateway activity is unavailable';
    globalThis.gatewayRequest = async () => { throw error; };
    let widget, settings;
    const ui = fixture({ overview: () => overview,
      activity: () => ({ ...activityData, history: { status: 'unavailable' } }),
    }, ({ ctx }) => {
      if (!widget) plugin.register({ ...ctx, register: (item) => { widget = item; },
        registerSettingsPage: (page) => { settings = page; } });
      return [widget.render(), settings.render()];
    });
    ui.draw();
    await flush();
    ui.draw();
    await flush();
    const brain = brainButton(ui);
    assert.equal(brain.children[1], 'Brain 1 · 19');
    for (const kind of ['recall', 'activity']) assert.ok(brain.title.split('\n').includes(`Last ${kind}: ${tooltip}`));
    for (const section of ['Recent recalls', 'Recent writes']) {
      const { children } = ui.find(({ type, props }) => type === 'div' && props.children?.[0]?.props?.children === section);
      assert.equal(children[1].type, 'p');
      assert.equal(children[1].props.children, message);
    }
    ui.text('Offline observation');
  });
}

test('the chip and Settings share a sixty-second poll and refresh when visible again', async (t) => {
  const timers = new Map();
  let next = 0;
  t.mock.method(window, 'setTimeout', (callback, ms) => { assert.equal(ms, 60_000); timers.set(++next, callback); return next; });
  t.mock.method(window, 'clearTimeout', (id) => { timers.delete(id); });
  const visible = (show) => {
    document.hidden = !show;
    document.dispatchEvent(new Event('visibilitychange'));
  };
  t.after(() => { document.hidden = false; });
  const empty = { status: 'available', recalls: [], writes: [] };
  let reply, loads = 0, rpcLoads = 0, widget, settings;
  globalThis.gatewayRequest = async () => { rpcLoads++; return { status: 'unavailable' }; };
  const chip = fixture({ overview: () => overview, activity: () => {
    loads++;
    return new Promise((resolve, reject) => { reply = { resolve, reject }; });
  } }, ({ ctx }) => {
    if (!widget) plugin.register({ ...ctx, register: (item) => { widget = item; },
      registerSettingsPage: (page) => { settings = page; } });
    return widget.render();
  });

  visible(false);
  chip.draw();
  assert.equal(loads, 0);
  const view = fixture({}, () => settings.render());
  view.draw();
  await flush();
  view.draw();
  visible(true);
  visible(true);
  assert.equal(loads, 1);
  visible(false);
  reply.resolve({ ...activityData, history: empty, observations: { total: 0, newest: null, pages: [] } });
  await flush();
  assert.equal(timers.size, 0);
  assert.equal(rpcLoads, 0);
  const emptyChip = brainButton(chip);
  assertBrainDot(emptyChip, 'var(--ui-success)');
  assert.ok(emptyChip.title.includes('Last recall: No recalls since setup'));
  assert.ok(emptyChip.title.includes('Last activity: No writes since setup'));
  assert.ok(emptyChip.title.includes('Newest observation: None'));
  view.text('No observation pages');
  view.unmount();

  visible(true);
  assert.equal(loads, 2);
  reply.resolve({ ...activityData, history: { ...activeHistory, recalls: [
    { ...activeHistory.recalls[0], count: 2 }, { time: activityTime, status: 'privacy_skip', count: 0, hits: [] },
  ] }, observations: { total: 0, newest: null, pages: [] } });
  await flush();
  assert.ok(brainButton(chip).title.includes('2 hits'));
  assert.equal(rpcLoads, 0, 'verified gateway history needs no second authority');
  const [[timer, trigger]] = timers;
  timers.delete(timer);
  trigger();
  assert.equal(loads, 3);
  reply.reject({ status: 404 });
  await flush();
  const missing = brainButton(chip);
  assert.equal(missing.title, 'Central Brain is not enabled for this agent profile');
  assert.equal(missing['aria-label'], missing.title);
  assertBrainDot(missing, 'var(--ui-text-quaternary)');
  assert.deepEqual(missing.children.slice(1), ['Brain']);
  missing.onClick();
  assert.equal(globalThis.navigation, '/settings?tab=plugins&plugin=central-brain&ppage=setup');
  const [[retry]] = timers;
  timers.get(retry)(); timers.delete(retry);
  reply.reject(new Error('private fixture detail'));
  await flush();
  const unavailable = brainButton(chip);
  assert.equal(unavailable['data-connection'], 'unavailable');
  assertBrainDot(unavailable, 'var(--ui-red)');
  assert.equal(unavailable.children[1], 'Brain ? · ?');
  assert.equal(unavailable['aria-label'], 'Brain, Unavailable, Pages written: Not loaded, Observation pages: Not loaded');
  assert.ok(unavailable.title.includes('Observation pages: Not loaded'));
  assert.ok(unavailable.title.includes('Newest observation: Not loaded'));
  assert.ok(!unavailable.title.includes('private fixture detail'));
  chip.unmount();
  assert.equal(timers.size, 0);
  visible(true);
  assert.equal(loads, 4);
});

test('a gateway timeout preserves inventory and the next poll recovers history', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  t.mock.method(window, 'setTimeout', (callback, ms) => setTimeout(callback, ms));
  t.mock.method(window, 'clearTimeout', (id) => clearTimeout(id));
  let requests = 0, widget;
  globalThis.gatewayRequest = async (method, params, timeoutMs) => {
    if (++requests === 1) {
      await new Promise((_, reject) => {
        if (timeoutMs !== undefined) setTimeout(() => reject(new Error('Gateway timeout')), timeoutMs);
      });
    }
    return activeHistory;
  };
  const chip = fixture({ activity: () => ({ ...activityData, history: { status: 'unavailable' } }) }, ({ ctx }) => {
    if (!widget) plugin.register({ ...ctx, registerSettingsPage() {}, register: (item) => { widget = item; } });
    return widget.render();
  });
  chip.draw();
  await flush();
  t.mock.timers.tick(9_999);
  await flush();
  assert.match(brainButton(chip).title, /Checking connection/);
  t.mock.timers.tick(1);
  await flush();
  const { title } = brainButton(chip);
  assert.match(title, /Observation pages: 19/);
  assert.match(title, /Last recall: Unavailable/);
  t.mock.timers.tick(60_000);
  await flush();
  assert.equal(requests, 2);
  assert.match(brainButton(chip).title, /1 hit/);
  document.dispatchEvent(new Event('visibilitychange'));
  await flush();
  assert.equal(requests, 3);
  chip.unmount();
});

test('the overview toggle saves only a confirmed Auto-Observe preference', async () => {
  let enabled = true;
  let respond;
  const ui = fixture({ overview: () => ({ ...overview, features: { ...overview.features, auto_observe: enabled } }),
    'auto-observe': ({ enabled: next }) => new Promise((resolve) => { respond = () => {
      enabled = next;
      resolve({ result: 'saved', enabled });
    }; }), activity: () => ({ ...activityData, history_binding: undefined, history: { ...activeHistory, writes: [
      { time: activityTime, source: 'auto_observe', result: 'handed_over', reason: 'kanban_created' },
    ] } }),
  }, Settings);
  ui.draw();
  await flush();
  const toggle = () => ui.find((el) => el.props['aria-label'] === 'Auto-Observe');
  assert.equal(toggle().checked, true);
  await flush();
  const saving = toggle().onCheckedChange(false);
  assert.equal(toggle().disabled, true);
  assert.deepEqual(ui.calls.find(({ route }) => route === 'auto-observe').options.body, { enabled: false });
  assert.ok(ui.draw().some(({ props }) => props.children?.[0]?.endsWith?.('auto_observe: handed over (waiting to be saved)')));
  respond();
  await saving;
  ui.draw();
  await flush();
  assert.equal(toggle().checked, false);
});

for (const reply of [{ result: 'unknown', enabled: false }, { result: 'saved', enabled: true }]) {
  test(`Auto-Observe rejects unconfirmed save: ${JSON.stringify(reply)}`, async () => {
    const ui = fixture({ overview: () => ({ ...overview, features: { ...overview.features, auto_observe: true } }),
      'auto-observe': () => reply }, Settings);
    ui.draw();
    await flush();
    const toggle = () => ui.find((el) => el.props['aria-label'] === 'Auto-Observe');
    await toggle().onCheckedChange(false);
    assert.equal(toggle().checked, true);
    assert.equal(toggle().disabled, false);
    ui.text('Auto-Observe change could not be confirmed. Refresh or try again.');
  });
}

test('overview shows recall status and a skipped write without page links or a managed badge', async () => {
  const response = { ...activityData, history_binding: undefined, history: { status: 'available',
    recalls: [
      { time: activityTime, status: 'privacy_skip', reason: 'private_input', count: 0, hits: [] },
      { time: activityTime, status: 'privacy_skip', count: 0, hits: [] },
    ],
    writes: [{ time: activityTime, source: 'observation', result: 'skipped', reason: 'no_publication' }] },
    observations: { total: 1, newest: activityTime, pages: [{ ...observation, managed: false }] } };
  const view = fixture({ overview: () => overview, activity: () => response }, Settings);
  view.draw();
  await flush();
  view.draw();
  await flush();
  const time = localTime.format(new Date(activityTime));
  assert.ok(view.draw().some(({ props }) => props.children?.[0] === `${time} · skipped (private_input)`));
  assert.ok(view.draw().some(({ props }) => props.children?.[0] === `${time} · privacy_skip`));
  assert.ok(view.draw().some(({ props }) => props.children?.[0] === `${time} · observation: skipped (no_publication)`));
  assert.ok(!view.draw().some(({ props }) => ['by Central Brain', 'Page 42'].includes(props.children)));
});

test('overview labels each page count and puts the setup hint below the managed value', async () => {
  const ui = fixture({ overview: () => overview }, Settings);
  ui.draw();
  await flush();
  assert.equal(ui.find((el) => el.type === 'badge' && el.props.children === 'Connected').variant, 'success');
  assert.equal(ui.button('Change setup').variant, 'default');
  assert.equal(ui.button('Refresh').variant, 'secondary');
  const [managed, hint] = ui.row('Pages written by Central Brain').props.children;
  assert.equal(managed.props.children, 0);
  assert.equal(hint.type, 'small');
  assert.equal(hint.props.children, 'since the plugin was set up');
  assert.equal(ui.row('Observation pages'), 19);
  assert.equal(ui.row('All pages in space'), 200);
});

test('configured profile opens on the overview and launches setup only on request', async () => {
  const ui = fixture({ overview: () => overview, status: (body) => body ? status : {
    ...selectionStatus, site_input: overview.site,
  } }, Settings);
  ui.draw();
  ui.text('Checking connection…');
  await flush();
  assert.deepEqual(ui.overviewCalls.map(({ path, options }) => [path, options.body]), [['/setup/overview', undefined]]);
  assert.deepEqual(ui.calls, []);
  for (const text of ['Connected', 'Fixture Service (Service account)', 'Fixture (OBS)', 'On', 'Off',
    'fixture / ranking', 'None', 0, 19]) ui.text(text);
  featureBadges(ui, ['On', 'Off', 'Off']);
  await ui.click('Change setup');
  ui.draw();
  await flush();
  ui.text('Step 1 of 6 · Connection');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status']);
  assert.equal(ui.find((el) => el.type === 'select-item' && el.props.value === 'codex').children, 'codex (Fixture Service)');
  ui.input('Canonical Confluence site', 'https://other.example');
  assert.equal(ui.find((el) => el.type === 'select-item' && el.props.value === 'codex').children, 'codex');
  await ui.click('Use service account');
  await ui.click('Cancel');
  ui.text('Checking connection…');
  await flush();
  ui.text('Central Brain');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status', 'status', 'spaces', 'discard']);
  assert.equal(ui.overviewCalls.length, 2);
});

function featureBadges(ui, states) {
  for (const [index, title] of ['Auto-Recall', 'Auto-Write', 'Memory mirror'].entries()) {
    const label = `${title}: ${states[index]}`;
    assert.equal(ui.find((el) => el.type === 'badge' && el.props['aria-label'] === label).children, states[index]);
  }
}

test('one decorative 2:1 banner survives overview Refresh and setup transitions', async () => {
  const ui = fixture({ overview: () => overview }, Settings);
  ui.draw();
  await flush();
  const image = ui.find((el) => el.type === 'img');
  assert.equal(image.alt, '');
  assert.equal(image.width / image.height, 2);
  assert.equal(image.src, 'data:image/webp;base64,UklGRg==');
  await ui.click('Refresh');
  assert.equal(ui.find((el) => el.type === 'img').src, image.src);
  await flush();
  await ui.click('Change setup');
  assert.equal(ui.find((el) => el.type === 'img').src, image.src);
  await flush();
  await ui.click('Refresh');
  await ui.click('Cancel');
  ui.draw();
  await flush();
  assert.equal(ui.find((el) => el.type === 'img').src, image.src);
  assert.deepEqual(ui.headerCalls.map(({ path }) => path), ['/setup/header']);
});

test('an older backend with no header route still shows the overview', async () => {
  const ui = fixture({ overview: () => overview, header: () => { throw new Error('missing'); } }, Settings);
  ui.draw();
  await flush();
  ui.text('Connected');
  assert.ok(!ui.draw().some((el) => el.type === 'img'));
});

test('a pending header result does not update an unmounted overview', async () => {
  let resolve;
  const ui = fixture({ overview: () => overview, header: () => new Promise((done) => { resolve = done; }) }, Settings);
  ui.draw();
  await flush();
  ui.unmount();
  resolve({ webp: 'UklGRg==' });
  await flush();
  assert.ok(!ui.draw().some((el) => el.type === 'img'));
});

test('activating Site and Space links uses the Hermes SDK without opening a renderer window', async () => {
  const opened = [];
  const ui = fixture({ overview: () => overview }, Settings, {
    openExternal: async (url) => { opened.push(url); return true; },
  });
  ui.draw();
  await flush();
  assert.deepEqual(opened, []);
  for (const [label, url] of [[overview.site, overview.site], ['Fixture (OBS)', overview.space.url]]) {
    const link = ui.find((el) => el.type === 'a' && el.props.children === label);
    assert.equal(link.href, url);
    let prevented = false;
    await link.onClick({ preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
  }
  assert.deepEqual(opened, [overview.site, overview.space.url]);
});

test('a rejected openExternal call is handled without navigating the renderer', async () => {
  const ui = fixture({ overview: () => overview }, Settings, {
    openExternal: async () => { throw new Error('host unavailable'); },
  });
  ui.draw();
  await flush();
  const link = ui.find((el) => el.type === 'a');
  await assert.doesNotReject(async () => link.onClick({ preventDefault() {} }));
});

test('Documentation opens the three fixed GitHub files through the OS SDK', async () => {
  const opened = [];
  const ui = fixture({ overview: () => overview }, Settings, {
    openExternal: async (url) => { opened.push(url); return true; },
  });
  ui.draw();
  await flush();
  ui.text('Documentation');
  const files = ['README.md', 'RECALL.md', 'OBSERVATION-WRITER.md'];
  const urls = files.map((file) => `https://github.com/CFcon-CH/hermes-central-brain/blob/main/${file}`);
  for (const [index, file] of files.entries()) {
    const link = ui.find((el) => el.type === 'a' && el.props.children === file);
    assert.equal(link.href, urls[index]);
    let prevented = false;
    await link.onClick({ preventDefault: () => { prevented = true; } });
    assert.ok(prevented);
  }
  assert.deepEqual(opened, urls);
});

test('an older backend PNG does not replace the 2:1 banner', async () => {
  const ui = fixture({ overview: () => overview, header: () => ({ png: 'iVBORw0KGgo=' }) }, Settings);
  ui.draw();
  await flush();
  assert.ok(!ui.draw().some((el) => el.type === 'img'));
  ui.text('Connected');
});

test('unconfigured profile opens the wizard without user action', async () => {
  const ui = fixture({}, Settings);
  ui.draw();
  await flush();
  ui.draw();
  await flush();
  ui.text('Step 1 of 6 · Connection');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status']);
  assert.equal(ui.find((el) => el.type === 'img').alt, '');
  assert.equal(ui.headerCalls.length, 1);
});

test('overview keeps known settings visible when connection and counts cannot be verified', async () => {
  const ui = fixture({ overview: () => ({ ...overview, connection: 'error', reason: 'connection_binding_mismatch',
    account: { ...overview.account, name: '' }, space: { ...overview.space, name: '' },
    features: { recall: false, auto_write: true }, writer: { provider: 'fixture', model: 'writing' },
    managed_pages: { reason: 'confluence_timeout' }, space_pages: { reason: 'connection_not_verified' } }) }, Settings);
  ui.draw();
  await flush();
  assert.equal(ui.find((el) => el.type === 'badge' && el.props.children === 'Connection failed').variant, 'destructive');
  featureBadges(ui, ['Off', 'On', 'Off']);
  for (const text of ['Reason: connection_binding_mismatch', 'Service account',
    'OBS', 'On', 'Off', 'fixture / writing', 'Unavailable (confluence_timeout)', 19]) ui.text(text);
  assert.equal(ui.row('All pages in space'), 'Unavailable (connection_not_verified)');
  assert.equal(ui.button('Change setup').disabled, false);
});

test('overview shows the space count failure without hiding the other counts', async () => {
  const ui = fixture({ overview: () => ({ ...overview, space_pages: { reason: 'confluence_timeout' } }) }, Settings);
  ui.draw();
  await flush();
  assert.equal(ui.row('All pages in space'), 'Unavailable (confluence_timeout)');
  assert.equal(ui.row('Observation pages'), 19);
});

test('overview still renders when an older backend does not return a space count', async () => {
  const ui = fixture({ overview: () => ({ ...overview, space_pages: undefined }) }, Settings);
  ui.draw();
  await flush();
  assert.equal(ui.row('All pages in space'), 'Unavailable (count_not_supported)');
});

test('overview distinguishes saved Auto-Write from writing blocked by setup', async () => {
  const reason = 'service_account_check_required';
  const ui = fixture({ overview: () => ({ ...overview, connection: 'error', reason,
    features: { recall: false, auto_write: true, memory_mirror_opt_in: true }, auto_write_block_reason: reason }) }, Settings);
  ui.draw();
  await flush();
  featureBadges(ui, ['Off', 'On', 'On']);
  ui.find((el) => el.props.role === 'alert' && el.props.children === `Automatic writing is blocked (${reason}).`);
});

test('overview shows a pause even though the saved Auto-Write setting is on', async () => {
  const ui = fixture({ overview: () => ({ ...overview, writing_paused: true,
    features: { ...overview.features, auto_write: true, memory_mirror_opt_in: true } }) }, Settings);
  ui.draw();
  await flush();
  featureBadges(ui, ['On', 'On', 'On']);
  ui.text('Automatic writing is paused. Check and apply the connection again.');
});

test('Memory mirror is On only when saved Auto-Write and hub opt-in are both true', async () => {
  for (const [auto_write, memory_mirror_opt_in, mirror] of [
    [true, true, 'On'], [false, true, 'Off'], [true, false, 'Off'],
    [true, undefined, 'Off'], [true, 'true', 'Off'],
  ]) {
    const ui = fixture({ overview: () => ({ ...overview,
      features: { recall: true, auto_write, memory_mirror_opt_in } }) }, Settings);
    ui.draw();
    await flush();
    featureBadges(ui, ['On', auto_write ? 'On' : 'Off', mirror]);
  }
});

test('overview reports only a safe HTTP status or error class and can retry', async () => {
  const cases = [
    [Object.assign(new Error('private'), { statusCode: 401 }), 'HTTP 401'],
    [{ status: 503, message: 'private' }, 'HTTP 503'],
    [{ statusCode: 399 }, 'Unknown error'],
    [Object.assign(new Error('private'), { statusCode: 600 }), 'Error'],
    [new TypeError('private'), 'TypeError'],
    [null, 'Unknown error'],
  ];
  const ui = fixture({ overview: () => {
    if (!cases.length) return overview;
    throw cases[0][0];
  } }, Settings);
  ui.draw();
  await flush();
  for (const [, reason] of [...cases]) {
    ui.text(`Reason: ${reason}`);
    assert.ok(!ui.draw().some(({ props }) => String(props.children).includes('private')));
    cases.shift();
    await ui.click('Refresh');
    assert.equal(ui.button('Refresh').disabled, true);
    await flush();
  }
  ui.text('Connected');
});

function assertNoOpenAgents(ui) {
  assert.ok(!ui.draw().some(({ type, props }) => type === 'button' && props.children === 'Open agents'));
}

for (const [route, Page, error, reply, recovered] of [
  ['overview', Settings, { status: 404, message: 'private' }, overview, 'Connected'],
  ['status', Wizard, new Error("Error invoking remote method 'hermes:api': Error: 404: private"),
    { connection: 'service_selection', identities: [], identity_input: '', site_input: '' }, 'Choose a provisioned service account'],
]) {
  test(`${route} explains an HTTP 404 and Refresh retries the endpoint`, async () => {
    let requests = 0;
    const ui = fixture({ [route]: () => {
      if (requests++ === 0) throw error;
      return reply;
    } }, Page);
    ui.draw();
    await flush();
    ui.text('The active Hermes Desktop agent does not have a current, enabled Central Brain plugin. Open the agent list, select the agent that uses Central Brain, then press Refresh.');
    assertNoOpenAgents(ui);
    const visible = ui.draw().map(({ props }) => props.children);
    for (const text of ['Connection status unavailable', 'Reason: HTTP 404', 'Use legacy connector (read-only)', 'private']) {
      assert.ok(!visible.some((value) => typeof value === 'string' && value.includes(text)), text);
    }
    await ui.click('Refresh');
    ui.draw();
    await flush();
    ui.text(recovered);
    assert.equal(requests, 2);
  });
}

test('the 404 notice offers Open agents only when the host lists that action', async () => {
  const available = [{ id: 'nav.settings' }];
  const actions = [];
  const ui = fixture({ overview: () => { throw new Error('404: private'); } }, Settings, undefined, {
    listActions: () => available,
    runAction: (id) => {
      actions.push(id);
      return actions.length === 1 ? { ok: false, reason: 'unavailable', error: 'private action detail' } : { ok: true };
    },
  });
  ui.draw();
  await flush();
  assertNoOpenAgents(ui);
  available.push({ id: 'nav.agents' });
  const hint = 'Could not open the agent list. Open it manually, then select the agent that uses Central Brain.';
  assert.ok(!ui.draw().some(({ props }) => props.children === hint));
  await ui.click('Open agents');
  assert.equal(ui.text(hint).role, 'alert');
  assert.ok(!ui.draw().some(({ props }) => String(props.children).includes('private')));
  await ui.click('Open agents');
  assert.ok(!ui.draw().some(({ props }) => props.children === hint));
  assert.deepEqual(actions, ['nav.agents', 'nav.agents']);
  assert.equal(ui.overviewCalls.length, 1);
});

test('unmounted overview ignores both late success and late failure', async () => {
  for (const settle of [(resolve) => resolve(overview), (_, reject) => reject(new Error('late'))]) {
    let finish;
    const ui = fixture({ overview: () => new Promise((resolve, reject) => {
      finish = () => settle(resolve, reject);
    }) }, Settings);
    ui.draw();
    ui.unmount();
    finish();
    await flush();
    ui.text('Checking connection…');
  }
});
const space = { id: '1', name: 'Fixture', key: 'OBS' };
const selectionStatus = { connection: 'service_selection', identities: ['codex'], identity_input: 'codex',
  site_input: 'https://fixture.atlassian.net' };
const status = { connection: 'connected', draft: 'draft-1', revision: 'initial',
  nodes: ['Atlassian', 'Development/General', 'Development/DC Apps', 'Operations'] };

function fixture(overrides = {}, Page = Wizard, os, appActions) {
  const calls = [], overviewCalls = [], headerCalls = [], activityCalls = [], slots = [], effects = [];
  let index = 0;
  const hooks = {
    effect(callback, deps) {
      const slot = index++;
      if (slots[slot]?.deps.length === deps.length && deps.every((dep, i) => dep === slots[slot].deps[i])) return;
      effects.push(() => {
        slots[slot]?.cleanup?.();
        slots[slot] = { deps, cleanup: callback() };
      });
    },
    ref(value) { return slots[index++] ??= { current: value }; },
    state(initial) {
      const slot = index++;
      if (!(slot in slots)) slots[slot] = typeof initial === 'function' ? initial() : initial;
      return [slots[slot], (value) => { slots[slot] = typeof value === 'function' ? value(slots[slot]) : value; }];
    },
  };
  function* elements(value) {
    if (Array.isArray(value)) { for (const item of value) yield* elements(item); }
    else if (value?.props) {
      if (typeof value.type === 'function') yield* elements(value.type(value.props));
      else {
        if (value.props.ref) value.props.ref.current = { focus() {} };
        yield value;
        yield* elements(value.props.children);
      }
    }
  }
  const responses = {
    overview: () => ({ configured: false }),
    activity: () => ({ connection: 'unconfigured', history: { status: 'unavailable' } }),
    header: () => ({ webp: 'UklGRg==' }),
    status: (body) => body ? status : selectionStatus, spaces: () => ({ ok: true, spaces: [space] }), validate: () => ({ ok: true }),
    check: ({ values }) => ({ ok: true, verification: 'verified', stages: { connection: 'passed' }, summary: {
      target: { space_id: '1', nodes: values.nodes }, features: values,
      ranker: values.recall || values.auto_write ? values.ranker : null, writer: values.auto_write ? values.writer : null,
    } }),
    apply: () => ({ result: 'saved' }), result: () => ({ result: 'saved' }), discard: () => ({ ok: true }), ...overrides,
  };
  const ctx = {
    os, ...appActions,
    setTimeout(callback, ms) {
      const id = window.setTimeout(callback, ms);
      return () => window.clearTimeout(id);
    },
    addEventListener(target, type, listener) {
      target.addEventListener(type, listener);
      return () => target.removeEventListener(type, listener);
    },
    async rest(path, options) {
      const route = path.split('/').at(-1).split('?')[0];
      ({ overview: overviewCalls, header: headerCalls, activity: activityCalls }[route] ?? calls).push({ route, options, path });
      return responses[route](options.body);
    },
  };
  function draw() {
    globalThis.hooks = hooks;
    index = 0;
    const tree = [...elements(Page({ ctx }))];
    effects.splice(0).forEach((fn) => fn());
    return tree;
  }
  function find(predicate) {
    const item = draw().find(predicate);
    assert.ok(item, 'expected UI element');
    return item.props;
  }
  const button = (label) => find((el) => el.type === 'button' && el.props.children === label);
  const click = async (label) => {
    const element = button(label);
    assert.equal(element.disabled, false, label);
    await element.onClick();
  };
  const text = (value) => find((el) => el.props.children === value);
  const row = (label) => find((el) => el.type === 'div' &&
    Array.isArray(el.props.children) && el.props.children[0]?.type === 'dt' &&
    el.props.children[0].props.children === label).children[1].props.children;
  const input = (name, value) => find((el) => el.type === 'input' &&
    el.props.id === `central-brain-${name.replaceAll(' ', '-')}`).onChange({ target: { value } });
  function unmount() {
    mountedFixtures.delete(unmount);
    slots.forEach((slot) => slot?.cleanup?.());
  }
  mountedFixtures.add(unmount);
  return { draw, button, click, input, find, text, row, calls, overviewCalls, headerCalls, activityCalls, unmount };
}

async function openSpace(ui) {
  ui.draw();
  await flush();
  await ui.click('Use service account');
  assert.equal(ui.button('Continue').disabled, true);
  ui.input('Filter spaces', 'no-match');
  ui.text('No matching spaces.');
  ui.input('Filter spaces', 'obs');
  ui.find((el) => el.props.type === 'radio').onChange();
  await ui.click('Continue');
}

async function throughCheck(ui, write) {
  await openSpace(ui);
  if (write) for (const name of ['Auto-Recall', 'Auto-Write']) {
    ui.find((el) => el.type === 'switch' && el.props['aria-label'] === name).onCheckedChange(true);
  }
  await ui.click('Continue');
  if (write) for (const [kind, model] of [['Recall model', 'ranking'], ['Writer model', 'writing']]) {
    ui.input(`${kind}-provider`, 'fixture');
    ui.input(`${kind}-model`, model);
  }
  await ui.click('Continue');
  if (write) {
    await ui.click('Show more nodes');
    ui.input('Operations parent page ID', '2');
    await ui.click('Show fewer nodes');
    await ui.click('Continue');
  }
  assert.equal(ui.button('Continue').disabled, true);
  await ui.click('Check');
  await ui.click('Continue');
}

test('Check and Review do not save; Apply uses the checked write-enabled draft', async () => {
  const ui = fixture();
  await throughCheck(ui, true);
  assert.ok(!ui.calls.some(({ route }) => route === 'apply'));
  await ui.click('Apply');
  const apply = ui.calls.at(-1);
  assert.deepEqual({ ...apply.options.body, operation: 'opaque' }, {
    draft: 'draft-1', verification: 'verified', operation: 'opaque', consent: true,
    values: ui.calls.find(({ route }) => route === 'check').options.body.values,
  });
  await ui.click('Done');
  assert.equal(globalThis.navigation, '/settings');
  ui.unmount();
});

test('Review shows the anonymous notice when write scopes were not advertised', async () => {
  const notice = 'service_account_write_scopes_unverified';
  const ui = fixture({ check: ({ values }) => ({ ok: true, verification: 'verified', stages: { [notice]: 'notice' },
    summary: { target: { space_id: '1', nodes: values.nodes }, features: values,
      ranker: values.ranker, writer: values.writer } }) });
  await throughCheck(ui, true);
  ui.text(notice);
  assert.equal(ui.button('Apply').disabled, false);
});

test('an uncertain Apply is reconciled once, not submitted again', async () => {
  const ui = fixture({ apply: () => { throw new Error('lost response'); } });
  await throughCheck(ui, false);
  await ui.click('Apply');
  ui.text('Save unconfirmed');
  await ui.click('Check result');
  assert.equal(ui.calls.filter(({ route }) => route === 'apply').length, 1);
  assert.match(ui.calls.at(-1).path, new RegExp(`operation=${ui.calls.at(-2).options.body.operation}$`));
  ui.text('Saved');
});

test('Done after changing setup reloads the overview rather than navigating away', async () => {
  const ui = fixture({ overview: () => overview }, Settings);
  ui.draw();
  await flush();
  await ui.click('Change setup');
  await throughCheck(ui, false);
  await ui.click('Apply');
  await ui.click('Done');
  ui.text('Checking connection…');
  await flush();
  ui.text('Central Brain');
  assert.equal(ui.overviewCalls.length, 2);
});

test('Cancel returns from editing even when there is no active server draft', async () => {
  const ui = fixture({ overview: () => overview, status: () => ({ connection: 'unavailable' }) }, Settings);
  ui.draw();
  await flush();
  await ui.click('Change setup');
  ui.draw();
  await flush();
  await ui.click('Cancel');
  ui.text('Checking connection…');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status']);
});

for (const [failure, error] of [
  ['rejected', new Error('private backend detail')],
  ['timed out', new DOMException('private backend detail', 'TimeoutError')],
]) {
  test(`editing returns to a refreshed overview when discard ${failure}`, async () => {
    const ui = fixture({ overview: () => overview, discard: async () => { throw error; } }, Settings);
    ui.draw();
    await flush();
    await ui.click('Change setup');
    if (failure === 'rejected') {
      ui.draw();
      await flush();
      await ui.click('Use service account');
      await ui.click('Cancel');
    } else {
      await openSpace(ui);
      await ui.click('Cancel');
      await ui.click('Discard draft');
    }
    ui.text('Checking connection…');
    await flush();
    ui.text('Central Brain');
    ui.find(({ props }) => props.role === 'alert' &&
      props.children === 'Draft cleanup on the server could not be confirmed.');
    assert.equal(ui.overviewCalls.length, 2);
    assert.deepEqual(ui.calls.map(({ route }) => route),
      ['status', 'status', 'spaces', 'discard']);
    assert.deepEqual(ui.calls.at(-1).options, { method: 'POST', body: { draft: status.draft }, timeoutMs: 5000 });
  });
}

test('Cancel confirms discard without saving', async () => {
  const ui = fixture();
  await openSpace(ui);
  await ui.click('Back');
  await ui.click('Cancel');
  await ui.click('Keep editing');
  await ui.click('Cancel');
  await ui.click('Discard draft');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status', 'status', 'spaces', 'discard', 'status']);
  ui.text('Step 1 of 6 · Connection');
});

test('connection recovery and space retry do not select an arbitrary space', async () => {
  let statuses = 0, lists = 0;
  const ui = fixture({ status: (body) => {
    if (statuses++ === 0) throw new Error('Error invoking remote method \'hermes:api\': Error: 503: private gateway detail');
    return body ? status : selectionStatus;
  }, spaces: () => lists++ === 0 ? { ok: false, stage: 'space', message: 'Listing failed' } : { ok: true, spaces: [] } });
  ui.draw();
  await flush();
  ui.text('Connection status unavailable');
  ui.text('Reason: HTTP 503');
  assert.equal(ui.button('Use service account').disabled, true);
  await ui.click('Refresh');
  await ui.click('Use service account');
  ui.text('Listing failed');
  await ui.click('Retry spaces');
  assert.equal(ui.button('Continue').disabled, true);
});

test('space discovery asks for a fresh verification after draft expiry', async () => {
  let attempts = 0;
  const ui = fixture({ spaces: () => attempts++ ? { ok: true, spaces: [space] }
    : { ok: false, stage: 'connection', message: 'Connection changed. Verify the service account again.' } });
  ui.draw();
  await flush();
  await ui.click('Use service account');
  ui.text('Connection changed. Verify the service account again.');
  await ui.click('Use service account');
  ui.text('Step 2 of 6 · Space');
  assert.equal(ui.calls.filter(({ route }) => route === 'spaces').length, 2);
});

test('a transport failure listing spaces can be retried with the same draft', async () => {
  let attempts = 0;
  const ui = fixture({ spaces: () => {
    if (!attempts++) throw new Error('private detail');
    return { ok: true, spaces: [space] };
  } });
  ui.draw();
  await flush();
  await ui.click('Use service account');
  ui.text('Could not list spaces. Retry or check the connection.');
  await ui.click('Retry spaces');
  assert.deepEqual(ui.calls.filter(({ route }) => route === 'spaces').map(({ path }) => path),
    ['/setup/spaces?draft=draft-1', '/setup/spaces?draft=draft-1']);
});

test('retired settings offer service-account setup and no alias path', async () => {
  const ui = fixture({ status: () => ({ ...selectionStatus, identities: ['codex', 'claude'], identity_input: '',
    reason: 'legacy_connector_removed' }) });
  ui.draw();
  await flush();
  ui.text('The legacy connector was removed. Choose a provisioned service account.');
  assert.equal(ui.button('Use service account').disabled, true);
  assert.ok(!ui.draw().some(({ props }) => String(props.children).includes('Use alias')));
});

test('service setup needs explicit identity and site and reuses compatible draft fields', async () => {
  const ui = fixture({ status: (body) => {
    if (!body) return { ...selectionStatus, site_input: '' };
    assert.deepEqual(body, { transport: 'service_account', identity: 'codex', site: 'https://fixture.atlassian.net' });
    return { ...status, transport: 'service_account', defaults: { space_id: space.id, space_key: space.key } };
  }, check: () => ({ ok: true, verification: 'fixture', stages: { nodes: 'skipped' } }) });
  ui.draw();
  await flush();
  assert.equal(ui.button('Use service account').disabled, true);
  ui.find((el) => el.type === 'sdk-select').onValueChange('codex');
  assert.equal(ui.button('Use service account').disabled, true);
  ui.input('Canonical Confluence site', 'https://fixture.atlassian.net');
  await ui.click('Use service account');
  for (let index = 0; index < 3; index++) await ui.click('Continue');
  await ui.click('Check');
  ui.text('nodes: skipped');
});

test('an unmatched saved space requires selection and Check reports a safe reason', async () => {
  const ui = fixture({ status: (body) => {
    if (!body) return selectionStatus;
    return { ...status, defaults: { space_id: 'not-accessible', space_key: 'OTHER' } };
  }, check: () => ({ ok: false, stage: 'connection', reason: 'read_unavailable', message: 'Retry', stages: {} }) });
  ui.draw();
  await flush();
  await ui.click('Use service account');
  assert.equal(ui.button('Continue').disabled, true);
  ui.find((el) => el.props.type === 'radio').onChange();
  await ui.click('Continue');
  assert.deepEqual(ui.draw().filter((el) => el.type === 'switch').map((el) => el.props['aria-label']), ['Auto-Recall', 'Auto-Write']);
  await ui.click('Continue');
  await ui.click('Continue');
  await ui.click('Check');
  ui.text('Retry (read_unavailable)');
});

test('invalid model stays on its step and a changed connection clears the draft', async () => {
  let validations = 0;
  const ui = fixture({ validate: () => validations++ === 0 ? { ok: false, message: 'Invalid model' } : { ok: true },
    check: () => ({ ok: false, stage: 'connection', message: 'Connection changed', stages: {} }) });
  await openSpace(ui);
  await ui.click('Continue');
  await ui.click('Continue');
  ui.text('Invalid model');
  await ui.click('Continue');
  await ui.click('Check');
  assert.equal(ui.button('Use service account').disabled, false);
  ui.text('Connection changed');
  ui.text('Step 1 of 6 · Connection');
});

test('Check rejects a stale space and requires selection from a fresh listing', async () => {
  const replacement = { ...space, id: '2', key: 'NEW' };
  let lists = 0;
  const ui = fixture({ spaces: () => ({ ok: true, spaces: [lists++ ? replacement : space] }),
    check: () => ({ ok: false, stage: 'space', message: 'Space changed', stages: {} }) });
  await openSpace(ui);
  await ui.click('Continue');
  await ui.click('Continue');
  await ui.click('Check');
  ui.text('Space changed');
  await ui.click('Retry spaces');
  assert.equal(ui.find((el) => el.props.type === 'radio').checked, false);
  assert.equal(ui.button('Continue').disabled, true);
});

test('Apply rejection requires a new Check', async () => {
  const ui = fixture({ apply: () => ({ result: 'rejected' }) });
  await throughCheck(ui, false);
  await ui.click('Apply');
  assert.equal(ui.button('Continue').disabled, true);
  ui.text('Not saved. Check the settings again.');
});

test('backend errors are safe, and no second request starts while a first is in flight', async () => {
  let resolveSpace;
  const ui = fixture({ status: (body) => ({ ...(body ? status : selectionStatus), writing_paused: true }),
    spaces: () => new Promise((resolve) => { resolveSpace = resolve; }),
    discard: () => { throw new Error('Upstream response is not shown'); },
  });
  ui.draw();
  await flush();
  ui.text('Automatic writing is paused. Check and apply the connection again.');
  const next = ui.button('Use service account').onClick;
  const pending = next();
  ui.text('Working…');
  await next();
  assert.equal(ui.calls.filter(({ route }) => route === 'spaces').length, 1);
  resolveSpace({ ok: true, spaces: [] });
  await pending;
  await ui.click('Back');
  await ui.click('Refresh');
  ui.text('Could not list spaces. Retry or check the connection.');
});

test('Check points back to a failing mapped parent', async () => {
  const ui = fixture({ check: () => ({ ok: false, stage: 'Operations', stages: {}, message: 'Wrong parent' }) });
  await openSpace(ui);
  ui.find((el) => el.type === 'switch' && el.props['aria-label'] === 'Auto-Write').onCheckedChange(true);
  await ui.click('Continue');
  await ui.click('Continue');
  await ui.click('Continue');
  await ui.click('Check');
  ui.text('Wrong parent');
  ui.find((el) => el.type === 'label' && el.props.children === 'Operations parent page ID');
});

test('Cancel without edits discards the draft directly', async () => {
  const ui = fixture();
  ui.draw();
  await flush();
  await ui.click('Use service account');
  await ui.click('Cancel');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status', 'status', 'spaces', 'discard', 'status']);
});

test('failed reconciliation stays unconfirmed and keeps the operation id', async () => {
  const ui = fixture({ apply: () => ({ result: 'unknown' }), result: () => { throw new Error('unavailable'); } });
  await throughCheck(ui, false);
  await ui.click('Apply');
  await ui.click('Check result');
  ui.text('Save unconfirmed');
  ui.text('Request failed. Retry or use the terminal setup wizard.');
});

test('late replies after the wizard unmounts do not navigate', async () => {
  for (const route of ['status', 'discard', 'spaces', 'validate', 'check', 'apply', 'result']) {
    let ui;
    let delay = false;
    const response = {
      status: selectionStatus, discard: { ok: true }, spaces: { ok: true, spaces: [space] },
      validate: { ok: true }, check: { ok: true, verification: 'v', stages: {}, summary: {
        target: { space_id: '1', nodes: {} }, features: { recall: false, auto_write: false },
      } }, apply: { result: 'saved' }, result: { result: 'saved' },
    };
    const late = async () => {
      await Promise.resolve();
      if (delay) ui.unmount();
      return response[route];
    };
    const overrides = { [route]: late };
    if (route === 'result') overrides.apply = () => ({ result: 'unknown' });
    ui = fixture(overrides);
    if (route === 'status') {
      delay = true;
      ui.draw();
      await flush();
    } else if (route === 'discard' || route === 'spaces') {
      ui.draw();
      await flush();
      delay = true;
      if (route === 'discard') {
        delay = false;
        await ui.click('Use service account');
        await ui.click('Back');
        delay = true;
        await ui.click('Refresh');
      } else {
        await ui.click('Use service account');
      }
    } else if (route === 'validate' || route === 'check') {
      await openSpace(ui);
      await ui.click('Continue');
      if (route === 'check') await ui.click('Continue');
      delay = true;
      await ui.click(route === 'check' ? 'Check' : 'Continue');
    } else {
      await throughCheck(ui, false);
      if (route === 'result') await ui.click('Apply');
      delay = true;
      await ui.click(route === 'apply' ? 'Apply' : 'Check result');
    }
    assert.equal(ui.calls.at(-1).route, route);
  }
});
