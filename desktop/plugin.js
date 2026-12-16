import { Button, Input, Switch, host, useValue } from '@hermes/plugin-sdk';
import { useEffect, useRef, useState } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';

const connectionHelp = 'Provision the service account and expected identity in this profile before connecting.';
const writingPaused = 'Automatic writing is paused. Check and apply the connection again.';
const checkLimits = 'Check verifies read access and advertised OAuth scopes. It does not prove write permissions or model access.';
const blankModel = () => ({ provider: '', model: '' });
export const emptyDraft = () => ({ space_id: '', space_key: '', recall: false, auto_write: false,
  ranker: blankModel(), writer: blankModel(), nodes: {} });
export const steps = (draft) => ['Connection', 'Space', 'Automation', 'Recall model',
  ...(draft.auto_write ? ['Nodes'] : []), 'Check', 'Review'];

export function change(draft, field, value) {
  if (field === 'space') return { ...draft, space_id: value.id, space_key: value.key, nodes: {} };
  const next = { ...draft, [field]: value };
  if (field === 'auto_write' && !next.auto_write) Object.assign(next, { writer: blankModel(), nodes: {} });
  if (!next.auto_write && !next.recall) next.ranker = blankModel();
  return next;
}

function actions(ctx) {
  return (route, payload) => ctx.rest(`/setup/${route}`, payload === undefined
    ? { timeoutMs: 60000 }
    : { method: 'POST', body: payload, timeoutMs: 60000 });
}

function requestReason(error) {
  const status = error?.statusCode ?? error?.status;
  if (Number.isInteger(status) && status >= 400 && status <= 599) return `HTTP ${status}`;
  // Electron's invoke() can discard custom properties but preserves this message prefix.
  const code = /^(?:Error invoking remote method 'hermes:api': )?(?:Error: )?([45][0-9]{2}):/.exec(error?.message);
  if (code) return `HTTP ${code[1]}`;
  if (['AbortError', 'TimeoutError', 'TypeError'].includes(error?.name)) return error.name;
  return error instanceof Error ? 'Error' : 'Unknown error';
}

function button(text, onClick, disabled = false) {
  return jsx(Button, { type: 'button', disabled, onClick, children: text });
}

function requestFailure(error) {
  const reason = requestReason(error);
  return reason === 'HTTP 404' ? { pluginMissing: true } : { reason };
}

function MissingPluginNotice({ ctx }) {
  const [openFailed, setOpenFailed] = useState(false);
  const canOpenAgents = ctx.listActions?.().some(({ id }) => id === 'nav.agents');
  return jsxs('div', { children: [
    jsx('p', { role: 'status', children: 'The active Hermes Desktop agent does not have a current, enabled Central Brain plugin. Open the agent list, select the agent that uses Central Brain, then press Refresh.' }),
    canOpenAgents && button('Open agents', () => setOpenFailed(!ctx.runAction('nav.agents').ok)),
    openFailed && jsx('p', { role: 'alert', children: 'Could not open the agent list. Open it manually, then select the agent that uses Central Brain.' }),
  ] });
}

function field(label, value, onChange, id = label) {
  return jsxs('label', { className: 'grid gap-1', htmlFor: id, children: [
    jsx('span', { children: label }), jsx(Input, { id, value, onChange: (event) => onChange(event.target.value) }),
  ] }, id);
}

function modelFields(title, value, edit) {
  return jsxs('fieldset', { className: 'grid gap-2', children: [jsx('legend', { children: title }),
    field('Provider', value.provider, (provider) => edit({ ...value, provider }), `${title}-provider`),
    field('Model', value.model, (model) => edit({ ...value, model }), `${title}-model`),
  ] });
}

function toggle(label, description, checked, onCheckedChange) {
  return jsxs('div', { className: 'flex items-center justify-between gap-4', children: [
    jsxs('div', { children: [jsx('div', { children: label }), jsx('p', { children: description })] }),
    jsx(Switch, { 'aria-label': label, checked, onCheckedChange }),
  ] });
}

function chooseSpace(choices, draft, edit, search, setSearch) {
  const query = search.toLowerCase().trim();
  const matches = choices.filter((row) => `${row.name} ${row.key}`.toLowerCase().includes(query));
  return jsxs('div', { className: 'grid gap-2', children: [
    field('Filter spaces', search, setSearch),
    jsx('p', { role: 'status', children: matches.length ? `${matches.length} matching spaces` : 'No matching spaces.' }),
    jsx('div', { role: 'group', 'aria-label': 'Current spaces', className: 'grid gap-2', children: matches.map((row) =>
      jsxs('label', { children: [jsx('input', { type: 'radio', name: 'central-brain-space',
        checked: draft.space_id === row.id, onChange: () => edit('space', row) }),
      ` ${row.name} (${row.key})`] }, row.id)) }),
  ] });
}

function review(summary, choice) {
  const model = (target) => target ? `${target.provider} / ${target.model}` : 'None';
  const parents = Object.entries(summary.target.nodes).map(([name, id]) => `${name}: ${id}`);
  const rows = [['Connection', 'Connected'], ['Space', `${choice.name} (${choice.key})`],
    ['Auto-Recall', summary.features.recall ? 'On' : 'Off'], ['Auto-Write', summary.features.auto_write ? 'On' : 'Off'],
    ['Recall model', model(summary.ranker)], ['Writer model', model(summary.writer)], ['Parents', parents.join(', ') || 'None']];
  return jsx('dl', { className: 'grid gap-2', children: rows.map(([title, value]) =>
    jsxs('div', { children: [jsx('dt', { children: title }), jsx('dd', { children: value, className: 'break-words' })] }, title)) });
}

function recovery(state, status, refresh, fields) {
  const text = { connected: 'Confluence read connection verified',
    service_selection: 'Choose a provisioned service account',
    unavailable: 'Connection status unavailable', loading: 'Checking connection…' };
  const reason = status?.reason;
  return jsxs('div', { children: [jsx('p', { role: 'status', children: text[state] }),
    reason && jsx('p', { children: reason === 'legacy_connector_removed'
      ? 'The legacy connector was removed. Choose a provisioned service account.' : `Reason: ${reason}` }),
    status?.writing_paused && jsx('p', { role: 'alert', children: writingPaused }),
    jsx('p', { children: connectionHelp }), fields,
    button('Refresh', () => refresh(), state === 'loading')] });
}

function serviceFields(identities, label, connect, identity, setIdentity, site, setSite) {
  return jsxs('div', { children: [jsxs('label', { children: ['Service account',
    jsx('select', { value: identity, onChange: (event) => setIdentity(event.target.value), children: [
      jsx('option', { value: '', children: 'Select an identity' }, ''),
      ...identities.map((key) => jsx('option', { value: key, children: label(key) }, key)),
    ] })] }), field('Canonical Confluence site', site, setSite),
    button('Use service account', connect, !identity || !site.trim())] });
}

function StatusRows({ nodes, stages }) {
  const mapped = Object.hasOwn(stages, 'nodes') ? ['nodes'] : nodes;
  return jsx('ul', { className: 'grid gap-1', children: ['connection', 'space', 'search', ...mapped].map((name) =>
    jsx('li', { children: `${name}: ${stages[name] ?? 'Not run'}` }, name)) });
}

function WriteScopeNotice({ stages }) {
  const code = 'service_account_write_scopes_unverified';
  return stages[code] === 'notice' ? jsx('p', { role: 'status', children: code }) : null;
}

export function Wizard({ ctx, onClose, overview }) {
  const api = actions(ctx);
  const live = useRef(true);
  const inFlight = useRef(false);
  const active = useRef(null);
  const heading = useRef(null);
  const operation = useRef(null);
  const [state, setState] = useState('Connection');
  const [connection, setConnection] = useState('loading');
  const [identities, setIdentities] = useState([]);
  const verified = useRef(overview && {
    identity: overview.verified_identity, site: overview.site, name: overview.account?.name,
  });
  const [identity, setIdentity] = useState('');
  const [site, setSite] = useState('');
  const [draft, setDraft] = useState(emptyDraft);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [choices, setChoices] = useState([]);
  const [search, setSearch] = useState('');
  const [expanded, setExpanded] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [checked, setChecked] = useState(null);
  const [stages, setStages] = useState({});
  const [saved, setSaved] = useState('');
  const flow = steps(draft);
  const position = flow.indexOf(state);
  const nodes = active.current?.nodes ?? [];
  const selection = () => ({ transport: 'service_account', identity, site: site.trim() });
  const connect = () => refresh(selection());
  const label = (key) => {
    const result = verified.current;
    return result?.identity === key && result.site === site.trim() && result.name ? `${key} (${result.name})` : key;
  };

  async function run(work, fallback = 'Request failed. Retry or use the terminal setup wizard.') {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try { await work(); }
    catch { if (live.current) setError(fallback); }
    finally {
      inFlight.current = false;
      if (live.current) setBusy(false);
    }
  }

  function clear() {
    setChecked(null); setStages({}); setDraft(emptyDraft()); setDirty(false);
    setChoices([]); setSearch(''); setExpanded(false);
  }

  function refresh(request) {
    return run(async () => {
      if (active.current?.draft) await api('discard', { draft: active.current.draft });
      if (!live.current) return;
      active.current = null;
      if (request) verified.current = null;
      clear(); setState('Connection'); setConnection('loading');
      let status;
      try {
        status = await api('status', request);
      } catch (error) {
        if (live.current) {
          active.current = requestFailure(error);
          setConnection('unavailable');
        }
        return;
      }
      if (!live.current) return;
      active.current = status;
      setConnection(status.connection);
      if (status.connection === 'service_selection') {
        setIdentities(status.identities);
        setIdentity(status.identity_input); setSite(status.site_input);
      }
      if (status.connection === 'connected') {
        verified.current = { ...request, name: status.account_name };
        setState('Space');
        await readSpaces(status);
      }
    }, 'Could not list spaces. Retry or check the connection.');
  }

  useEffect(() => {
    live.current = true;
    void refresh();
    return () => { live.current = false; };
  }, []);
  useEffect(() => { heading.current?.focus(); }, [state, saved]);

  function edit(fieldName, value) {
    setDraft((old) => change(old, fieldName, value));
    setDirty(true); setChecked(null); setStages({});
  }

  function report(reply) {
    setError(reply.reason ? `${reply.message} (${reply.reason})` : reply.message);
    if (reply.stage === 'connection') {
      verified.current = null;
      clear(); setConnection('unavailable'); setState('Connection');
    } else if (nodes.includes(reply.stage)) {
      setExpanded(true); setState('Nodes');
    } else if (reply.stage === 'space') {
      clear(); setState('Space');
    }
  }

  async function readSpaces(status) {
    const reply = await api(`spaces?draft=${status.draft}`);
    if (!live.current) return;
    if (reply.ok) {
      const defaults = status.defaults;
      setChoices(reply.spaces);
      if (defaults && reply.spaces.some((row) => row.id === defaults.space_id && row.key === defaults.space_key)) {
        setDraft({ ...emptyDraft(), ...defaults });
      }
    } else if (reply.stage === 'connection') {
      report(reply);
    } else {
      setError(reply.message);
    }
  }

  function loadSpaces() {
    return run(() => readSpaces(active.current), 'Could not list spaces. Retry or check the connection.');
  }

  function check() {
    return run(async () => {
      const current = active.current;
      const reply = await api('check', { draft: current.draft, revision: current.revision, values: draft });
      if (!live.current) return;
      setStages(reply.stages);
      if (reply.ok) setChecked(reply);
      else report(reply);
    });
  }

  function apply() {
    return run(async () => {
      operation.current = globalThis.crypto.randomUUID().replaceAll('-', '');
      let outcome = 'unknown';
      try {
        const reply = await api('apply', { draft: active.current.draft, verification: checked.verification,
          operation: operation.current, consent: true, values: draft });
        outcome = reply.result;
      } catch { /* Reconcile; never resubmit a save with an unknown result. */ }
      if (live.current) finish(outcome);
    });
  }

  function finish(outcome) {
    if (outcome === 'rejected') {
      setChecked(null); setState('Check'); setError('Not saved. Check the settings again.');
    } else setSaved(outcome);
  }

  function reconcile() {
    return run(async () => {
      const reply = await api(`result?draft=${active.current.draft}&operation=${operation.current}`);
      if (live.current) finish(reply.result);
    });
  }

  function discard() {
    setConfirm(false);
    if (!onClose) return refresh();
    return run(async () => {
      let cleanupUnconfirmed = false;
      try {
        if (active.current?.draft) await ctx.rest('/setup/discard', {
          method: 'POST', body: { draft: active.current.draft }, timeoutMs: 5000,
        });
      } catch {
        cleanupUnconfirmed = true;
      }
      if (live.current) onClose(cleanupUnconfirmed);
    });
  }

  if (saved) return jsxs('section', { className: 'grid gap-4', children: [
    jsx('h2', { ref: heading, tabIndex: -1, children: saved === 'saved' ? 'Saved' : 'Save unconfirmed' }),
    jsx('p', { role: 'status', children: saved === 'saved'
      ? 'Restart any running gateway and start a new session.' : 'Check the result without repeating Apply.' }),
    error && jsx('p', { role: 'alert', children: error }),
    saved === 'saved' ? button('Done', () => onClose ? onClose(false) : host.navigate('/settings'), busy)
      : button('Check result', reconcile, busy),
  ] });

  const content = {
    Connection: () => active.current?.pluginMissing
      ? jsxs('div', { children: [jsx(MissingPluginNotice, { ctx }), button('Refresh', () => refresh())] })
      : recovery(connection, active.current, refresh,
        serviceFields(identities, label, connect, identity, setIdentity, site, setSite)),
    Space: () => jsxs('div', { children: [jsx('p', { children: label(identity) }),
      !busy && !error && chooseSpace(choices, draft, edit, search, setSearch)] }),
    Automation: () => jsxs('div', { className: 'grid gap-4', children: [
      toggle('Auto-Recall', 'Add short, source-linked context to relevant primary turns.', draft.recall, (value) => edit('recall', value)),
      toggle('Auto-Write', 'Search related facts and submit a sanitized brief to the authorized writer.', draft.auto_write,
          (value) => edit('auto_write', value)),
    ] }),
    'Recall model': () => draft.recall || draft.auto_write ? jsxs('div', { className: 'grid gap-4', children: [
      modelFields('Recall model', draft.ranker, (value) => edit('ranker', value)),
      draft.auto_write && modelFields('Writer model', draft.writer, (value) => edit('writer', value)),
    ] }) : jsx('p', { children: 'No model is needed when both automations are off.' }),
    Nodes: () => jsxs('div', { className: 'grid gap-2', children: [
      ...nodes.slice(0, expanded ? nodes.length : 3).map((name) => field(`${name} parent page ID`, draft.nodes[name] ?? '',
        (value) => edit('nodes', { ...draft.nodes, [name]: value }))),
      button(expanded ? 'Show fewer nodes' : 'Show more nodes', () => setExpanded(!expanded), busy),
    ] }),
    Check: () => jsxs('div', { className: 'grid gap-2', children: [jsx('p', { children: checkLimits }),
      jsx(WriteScopeNotice, { stages }),
      jsx(StatusRows, { nodes: draft.auto_write ? Object.keys(draft.nodes).filter((name) => draft.nodes[name].trim()) : [], stages }),
      button('Check', check, busy)] }),
    Review: () => jsxs('div', { className: 'grid gap-2', children: [
      review(checked.summary, choices.find((row) => row.id === checked.summary.target.space_id)),
      jsx(WriteScopeNotice, { stages }),
      jsx('p', { children: checkLimits }),
    ] }),
  };
  const stopped = busy ||
    (state === 'Space' && (!draft.space_id || Boolean(error))) || (state === 'Check' && !checked);
  function following() {
    if (state === 'Review') return apply();
    if (state === 'Recall model' || state === 'Nodes') return run(async () => {
      const reply = await api('validate', { draft: active.current.draft, values: draft, stage: state });
      if (!live.current) return;
      if (reply.ok) setState(flow[position + 1]);
      else setError(reply.message);
    });
    setError(''); setState(flow[position + 1]);
  }
  return jsxs('section', { className: 'h-full overflow-auto', 'aria-busy': busy, children: [
    jsxs('div', { className: 'mx-auto grid max-w-3xl gap-5 p-4 sm:p-8', children: [
      jsx('h2', { ref: heading, tabIndex: -1, children: `Step ${position + 1} of ${flow.length} · ${state}` }),
      jsx('p', { children: 'Central Brain uses a checked profile-local Confluence connection.' }),
      jsx('fieldset', { disabled: busy, children: content[state]() }),
      busy && jsx('p', { role: 'status', children: 'Working…' }),
      error && jsx('p', { role: 'alert', children: error }),
      state === 'Space' && error && button('Retry spaces', loadSpaces, busy),
      confirm && jsxs('div', { role: 'group', 'aria-label': 'Discard draft?', children: [
        button('Keep editing', () => setConfirm(false)), button('Discard draft', discard),
      ] }),
      jsxs('footer', { className: 'flex flex-wrap gap-2', children: [
        button('Back', () => { setChecked(null); setError(''); setState(flow[position - 1]); }, busy || position === 0),
        state !== 'Connection' && button(state === 'Review' ? 'Apply' : 'Continue', following, stopped || confirm),
        button('Cancel', () => dirty ? setConfirm(true) : discard(), busy || confirm),
      ] }),
      jsx('p', { children: 'Terminal alternative: hermes memory setup central-brain' }),
    ] }),
  ] });
}

function overviewRows(data, ctx) {
  const link = (url, label) => jsx('a', { href: url, target: '_blank', rel: 'noreferrer',
    onClick: (event) => {
      event.preventDefault();
      return ctx.os.openExternal(url).catch(() => false);
    },
    className: 'underline break-all', children: label });
  const model = (target) => target ? `${target.provider} / ${target.model}` : 'None';
  const count = (value) => value.total ?? `Unavailable (${value.reason})`;
  return [
    ['Account', data.account.name ? `${data.account.name} (${data.account.type})` : data.account.type],
    ['Site URL', link(data.site, data.site)],
    ['Space', link(data.space.url, data.space.name ? `${data.space.name} (${data.space.key})` : data.space.key)],
    ['Auto-Recall', data.features.recall ? 'On' : 'Off'],
    ['Auto-Write (saved setting)', data.features.auto_write ? 'On' : 'Off'],
    ['Ranker model', model(data.ranker)], ['Writer model', model(data.writer)],
    ['Pages written by Central Brain', jsxs('div', { children: [
      jsx('span', { children: count(data.managed_pages) }),
      jsx('small', { className: 'block text-xs', children: 'since the plugin was set up' }),
    ] })],
    ['Observation pages', count(data.observations)],
    ['All pages in space', count(data.space_pages ?? { reason: 'count_not_supported' })],
  ];
}

export function Settings({ ctx }) {
  const [data, setData] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [editing, setEditing] = useState(false);
  const [cleanupUnconfirmed, setCleanupUnconfirmed] = useState(false);
  useEffect(() => {
    let current = true;
    async function load() {
      try {
        const summary = await ctx.rest('/setup/overview', { timeoutMs: 12000 });
        if (current) setData(summary);
      } catch (error) {
        if (current) setData(requestFailure(error));
      }
    }
    void load();
    return () => { current = false; };
  }, [ctx, attempt]);

  const refresh = () => { setData(null); setAttempt((previous) => previous + 1); };
  function closeWizard(unconfirmed) {
    setCleanupUnconfirmed(unconfirmed);
    setEditing(false);
    refresh();
  }
  if (editing) return jsx(Wizard, { ctx, onClose: closeWizard, overview: data });
  if (data?.configured === false) return jsx(Wizard, { ctx });
  const status = data === null ? 'Checking connection…'
    : data.connection === 'connected' ? 'Connected'
    : data.connection === 'error' ? 'Connection failed' : 'Connection status unavailable';
  return jsx('section', { className: 'h-full overflow-auto', 'aria-busy': data === null, children:
    jsxs('div', { className: 'mx-auto grid max-w-3xl gap-5 p-4 sm:p-8', children: [
      jsx('h2', { children: 'Central Brain overview' }),
      data?.pluginMissing ? jsx(MissingPluginNotice, { ctx }) : jsx('p', { role: 'status', children: status }),
      cleanupUnconfirmed && jsx('p', { role: 'alert', children: 'Draft cleanup on the server could not be confirmed.' }),
      data?.reason && jsx('p', { children: `Reason: ${data.reason}` }),
      data?.auto_write_block_reason && jsx('p', { role: 'alert', children: `Automatic writing is blocked (${data.auto_write_block_reason}).` }),
      data?.writing_paused && jsx('p', { role: 'alert', children: writingPaused }),
      data?.configured && jsx('dl', { className: 'grid gap-2', children: overviewRows(data, ctx).map(([title, value]) =>
        jsxs('div', { children: [jsx('dt', { children: title }), jsx('dd', { children: value, className: 'break-words' })] }, title)) }),
      jsxs('footer', { className: 'flex flex-wrap gap-2', children: [
        data?.configured && button('Change setup', () => setEditing(true)),
        button('Refresh', refresh, data === null),
      ] }),
    ] }),
  });
}

function ScopedSettings({ ctx }) {
  const profile = useValue(host.state.profile);
  const backend = useValue(host.state.connectionId);
  return jsx(Settings, { ctx }, `${backend}:${profile}`);
}

export default {
  id: 'central-brain', name: 'Central Brain', defaultEnabled: false,
  register(ctx) {
    return ctx.registerSettingsPage({ id: 'setup', title: 'Central Brain', icon: 'database',
      render: () => jsx(ScopedSettings, { ctx }) });
  },
};
