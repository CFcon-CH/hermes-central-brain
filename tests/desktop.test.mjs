import test from 'node:test';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';

const mocks = {
  '@hermes/plugin-sdk': `export const host = {state:{profile:'profile', connectionId:'backend'}, navigate:(url)=>globalThis.navigation=url}, Button='button', Input='input', Switch='switch', useValue=(atom)=>atom;`,
  react: `export const useEffect=(...args)=>globalThis.hooks.effect(...args), useRef=(...args)=>globalThis.hooks.ref(...args), useState=(...args)=>globalThis.hooks.state(...args);`,
  'react/jsx-runtime': `export const jsx=(type,props,key)=>({type,props,key}), jsxs=jsx;`,
};
registerHooks({ resolve(specifier, context, next) {
  if (specifier in mocks) return { url: 'data:text/javascript,' + encodeURIComponent(mocks[specifier]), shortCircuit: true };
  return next(specifier, context);
} });
const { default: plugin, Settings, steps, change, emptyDraft } = await import('../desktop/plugin.js');

test('registers a scoped native Settings page with no eager network calls', () => {
  const pages = [];
  plugin.register({ registerSettingsPage: (page) => pages.push(page) });
  assert.equal(pages.length, 1);
  assert.equal(pages[0].title, 'Central Brain');
  const scoped = pages[0].render();
  assert.equal(scoped.type(scoped.props).key, 'backend:profile');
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
const space = { id: '1', name: 'Fixture', key: 'OBS' };
const status = { connection: 'connected', draft: 'draft-1', revision: 'initial',
  nodes: ['Atlassian', 'Development/General', 'Development/DC Apps', 'Operations'] };

function fixture(overrides = {}) {
  const calls = [], slots = [], effects = [];
  let index = 0;
  globalThis.hooks = {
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
    status: () => status, spaces: () => ({ ok: true, spaces: [space] }), validate: () => ({ ok: true }),
    check: ({ values }) => ({ ok: true, verification: 'verified', stages: { connection: 'passed' }, summary: {
      target: { space_id: '1', nodes: values.nodes }, features: values,
      ranker: values.recall || values.auto_write ? values.ranker : null, writer: values.auto_write ? values.writer : null,
    } }),
    apply: () => ({ result: 'saved' }), result: () => ({ result: 'saved' }), discard: () => ({ ok: true }), ...overrides,
  };
  const ctx = { rest: async (path, options) => {
    const route = path.split('/').at(-1).split('?')[0];
    calls.push({ route, options, path });
    return responses[route](options.body);
  } };
  function draw() {
    index = 0;
    const tree = [...elements(Settings({ ctx }))];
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
  const input = (id, value) => find((el) => el.type === 'input' && el.props.id === id).onChange({ target: { value } });
  return { draw, button, click, input, find, text, calls, unmount: () => slots.forEach((slot) => slot?.cleanup?.()) };
}

async function openSpace(ui) {
  ui.draw();
  await flush();
  await ui.click('Continue');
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

test('Cancel confirms discard without saving', async () => {
  const ui = fixture();
  await openSpace(ui);
  await ui.click('Back');
  await ui.click('Cancel');
  await ui.click('Keep editing');
  await ui.click('Cancel');
  await ui.click('Discard draft');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status', 'spaces', 'discard', 'status']);
  ui.text('Step 1 of 6 · Connection');
});

test('connection recovery and space retry do not select an arbitrary space', async () => {
  let statuses = 0, lists = 0;
  const ui = fixture({ status: () => {
    if (statuses++ === 0) throw new Error('Unavailable');
    return status;
  }, spaces: () => lists++ === 0 ? { ok: false, stage: 'space', message: 'Listing failed' } : { ok: true, spaces: [] } });
  ui.draw();
  await flush();
  ui.text('Connection status unavailable');
  ui.text('Reason: status_request_failed');
  assert.equal(ui.button('Continue').disabled, true);
  await ui.click('Refresh');
  await ui.click('Continue');
  ui.text('Listing failed');
  await ui.click('Retry spaces');
  assert.equal(ui.button('Continue').disabled, true);
});

test('an ambiguous connection shows an anonymous reason and accepts an explicit alias', async () => {
  const ui = fixture({ status: (body) => {
    if (!body) return { connection: 'selection_required', reason: 'ALIAS_REQUIRED' };
    if (!body.alias) return { connection: 'selection_required', reason: 'ALIAS_REQUIRED' };
    assert.deepEqual(body, { transport: 'connector', alias: 'other-fixture' });
    return status;
  } });
  ui.draw();
  await flush();
  ui.text('Choose a Confluence account');
  ui.text('Reason: ALIAS_REQUIRED');
  ui.text('Provision the service account and expected identity in this profile before connecting. Legacy connectors are read-only.');
  assert.equal(ui.button('Continue').disabled, true);
  ui.input('Confluence account alias', ' other-fixture ');
  await ui.click('Use alias');
  assert.equal(ui.calls.at(-1).options.method, 'POST');
  assert.doesNotMatch(ui.calls.at(-1).path, /other-fixture/);
  await ui.click('Continue');
  assert.equal(ui.calls.at(-1).route, 'spaces');
});

test('service setup needs explicit identity and site and reuses compatible draft fields', async () => {
  const ui = fixture({ status: (body) => {
    if (!body) return { connection: 'service_selection', identities: ['codex'], site_input: '' };
    assert.deepEqual(body, { transport: 'service_account', identity: 'codex', site: 'https://fixture.atlassian.net' });
    return { ...status, transport: 'service_account', defaults: { space_id: space.id, space_key: space.key } };
  }, check: () => ({ ok: true, verification: 'fixture', stages: { nodes: 'skipped' } }) });
  ui.draw();
  await flush();
  assert.equal(ui.button('Use service account').disabled, true);
  ui.find((el) => el.type === 'select').onChange({ target: { value: 'codex' } });
  assert.equal(ui.button('Use service account').disabled, true);
  ui.input('Canonical Confluence site', 'https://fixture.atlassian.net');
  await ui.click('Use service account');
  for (let index = 0; index < 4; index++) await ui.click('Continue');
  await ui.click('Check');
  ui.text('nodes: skipped');
});

test('explicit legacy selection hides Auto-Write and reports anonymous CHECK reasons', async () => {
  const ui = fixture({ status: (body) => {
    if (!body) return { connection: 'service_selection', identities: [], site_input: '' };
    assert.deepEqual(body, { transport: 'connector' });
    return { ...status, transport: 'connector', defaults: { space_id: 'not-accessible', space_key: 'OTHER' } };
  }, check: () => ({ ok: false, stage: 'connection', reason: 'read_unavailable', message: 'Retry', stages: {} }) });
  ui.draw();
  await flush();
  await ui.click('Use legacy connector (read-only)');
  await ui.click('Continue');
  assert.equal(ui.button('Continue').disabled, true);
  ui.find((el) => el.props.type === 'radio').onChange();
  await ui.click('Continue');
  assert.deepEqual(ui.draw().filter((el) => el.type === 'switch').map((el) => el.props['aria-label']), ['Auto-Recall']);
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
  assert.equal(ui.button('Continue').disabled, true);
  ui.text('Connection changed');
  ui.text('Step 1 of 6 · Connection');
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
  const ui = fixture({ status: () => ({ ...status, writing_paused: true }),
    spaces: () => new Promise((resolve) => { resolveSpace = resolve; }),
    discard: () => { throw new Error('Upstream response is not shown'); },
  });
  ui.draw();
  await flush();
  ui.text('Automatic writing is paused. Check and apply the connection again.');
  const next = ui.button('Continue').onClick;
  const pending = next();
  ui.text('Working…');
  await next();
  assert.equal(ui.calls.filter(({ route }) => route === 'spaces').length, 1);
  resolveSpace({ ok: true, spaces: [] });
  await pending;
  await ui.click('Back');
  await ui.click('Refresh');
  ui.text('Request failed. Retry or use the terminal setup wizard.');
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
  ui.find((el) => el.props.id === 'Operations parent page ID');
});

test('Cancel without edits discards the draft directly', async () => {
  const ui = fixture();
  ui.draw();
  await flush();
  await ui.click('Cancel');
  assert.deepEqual(ui.calls.map(({ route }) => route), ['status', 'discard', 'status']);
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
      status, discard: { ok: true }, spaces: { ok: true, spaces: [space] },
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
      await ui.click(route === 'discard' ? 'Refresh' : 'Continue');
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
