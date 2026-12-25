import { Badge, Button, Input, Select, SelectContent, SelectItem, SelectTrigger, SelectValue, STATUSBAR_AREAS,
  Switch, Tip, host, pluginSettingsHref, useValue } from '@hermes/plugin-sdk';
import { useEffect, useRef, useState } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';

const connectionHelp = 'Provision the service account and expected identity in this profile before connecting.';
const writingPaused = 'Automatic writing is paused. Check and apply the connection again.';
const checkLimits = 'Check verifies read access and advertised OAuth scopes. It does not prove write permissions or model access.';
const page = 'mx-auto grid max-w-3xl gap-4 p-4 sm:p-8';
const card = 'grid min-w-0 gap-4 rounded-lg border border-(--ui-stroke-secondary) p-4 sm:p-6';
const muted = 'text-sm text-(--ui-text-secondary)';
const footer = 'flex flex-wrap items-center justify-end gap-2 border-t border-(--ui-stroke-secondary) pt-4';
const scrollPage = 'h-full overflow-auto';
const pageTitle = 'text-xl font-semibold';
const sectionTitle = 'text-lg font-semibold';
const wrap = 'flex flex-wrap gap-2';
const compactGrid = 'grid gap-3';
const tile = 'grid min-w-0 content-start gap-2 rounded-md bg-muted p-4';
const columns = { gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 12rem), 1fr))' };
const docsRoot = 'https://github.com/CFcon-CH/hermes-central-brain/blob/main/';
const intro = 'Central Brain lets Hermes agents recall and share durable work findings in a Confluence Cloud space you choose.';
const activityFeeds = new WeakMap();
const activityInterval = 60_000;
const historyUnavailable = 'Gateway activity is unavailable';
const missingPluginLabel = 'Plugin not available for this agent';
const historyEmpty = 'No activity recorded';
const historyNotStarted = 'No agent turn since the gateway started';
const savingFails = 'Some observations are not saved yet. Retries follow the dates on the board. '
  + 'To send everything that waits again now, run: hermes central-brain resend';
const savingLabels = { failing: 'Connected, but saving fails', unproven: 'Connected, saving not proven yet',
  unknown: 'Connected, saving status unavailable' };
const reasons = new Map(Object.entries({
  brief_missing: 'no findings in reply',
  no_finding: 'the agent saw nothing worth saving',
  trivial_turn: 'short message without findings',
  user_opt_out: 'you asked not to save it',
  opt_out_unclear: 'unclear which reply you asked not to save, so nothing was taken from this one',
  agent_message: 'message from another agent',
  runtime_notice: 'notice from Hermes itself',
  privacy_skip: 'held back by the privacy filter',
  echo_skip: 'repeats the question or a known page',
  brief_invalid: 'findings were not in the expected form',
  input_unchecked: 'the message was too long to check completely',
  outbox_unavailable: 'the local queue was not available',
  duplicate_or_queue_full: 'already queued or the queue is full',
  expired: 'waited too long for the board and was dropped',
  handoff_deferred: 'kept, waiting for the board or a changed setup',
  handoff_unavailable: 'kept, the board was not available',
  kanban_created: 'waiting to be saved',
  already_published: 'already saved',
  incomplete_search: 'Confluence returned an incomplete page list',
  inventory_limit_reached: 'the limit of 500 managed pages is reached',
  token_unavailable: 'signing in to Confluence failed',
  connection_needs_attention: 'signing in to Confluence failed',
  connection_binding_mismatch: 'the account or site does not match the setup',
  brain_publication_paused: 'writing is paused until Check and Apply on the brain profile',
  brain_binding_required: 'the brain profile has no writing account',
  read_unavailable: 'Confluence did not answer',
  timeout: 'Confluence answered too slowly',
  publication_reconciliation_required: 'Confluence did not confirm the write',
  publication_readback_mismatch: 'Confluence did not confirm the write',
  not_attempted: 'the brain run did not send the finding',
  card_closed: 'the card was closed without a saved result',
  card_gone: 'the card was deleted',
  no_card: 'no card yet, check the setup of the profile',
  board_unread: 'the board is missing or cannot be read',
  not_processed: 'nobody works on the card',
  card_changed: 'the text of the card was changed after the hand-over',
  old_handoff: 'a card of an older version, handled by the catch-up',
  already_settled: 'every finding on the card already has a result',
  declined_not_durable: 'the brain judged it not durable',
  declined_out_of_scope: 'the brain judged it out of scope',
  brain_gone: 'the brain profile is missing, so nobody can tell what is saved',
}));
export const reasonText = (code) => reasons.get(code) ?? code;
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

function button(text, onClick, disabled = false, variant = 'secondary') {
  return jsx(Button, { type: 'button', variant, disabled, onClick, children: text });
}

function alert(text) {
  return jsx('p', { role: 'alert', className: 'rounded-md border border-(--ui-stroke-secondary) bg-muted p-3 text-sm', children: text });
}

function requestFailure(error) {
  const reason = requestReason(error);
  return reason === 'HTTP 404' ? { pluginMissing: true } : { reason };
}

function MissingPluginNotice({ ctx }) {
  const [openFailed, setOpenFailed] = useState(false);
  const canOpenAgents = ctx.listActions?.().some(({ id }) => id === 'nav.agents');
  return jsxs('div', { className: 'grid justify-items-start gap-3 text-sm', children: [
    jsx('p', { role: 'status', children: 'The active Hermes Desktop agent does not have a current, enabled Central Brain plugin. Open the agent list, select the agent that uses Central Brain, then press Refresh.' }),
    canOpenAgents && button('Open agents', () => setOpenFailed(!ctx.runAction('nav.agents').ok)),
    openFailed && alert('Could not open the agent list. Open it manually, then select the agent that uses Central Brain.'),
  ] });
}

function fieldGroup(label, id, help, control) {
  return jsxs('div', { className: 'grid min-w-0 gap-1.5', children: [
    jsx('label', { htmlFor: id, className: 'text-sm font-medium', children: label }),
    control,
    jsx('p', { id: `${id}-help`, className: muted, children: help }),
  ] }, id);
}

function field(label, help, value, onChange, name = label) {
  const id = `central-brain-${name.replaceAll(' ', '-')}`;
  return fieldGroup(label, id, help, jsx(Input, { id, value, className: 'border-(--ui-stroke-secondary)', 'aria-describedby': `${id}-help`,
    onChange: (event) => onChange(event.target.value) }));
}

function modelFields(title, value, edit) {
  return jsxs('fieldset', { className: 'grid gap-4', children: [jsx('legend', { className: 'mb-2 font-medium', children: title }),
    field('Provider', 'Enter the configured model provider.', value.provider, (provider) => edit({ ...value, provider }), `${title}-provider`),
    field('Model', 'Enter the model identifier for that provider.', value.model, (model) => edit({ ...value, model }), `${title}-model`),
  ] });
}

function toggle(label, description, checked, onCheckedChange, disabled = false) {
  return jsxs('div', { className: 'flex items-center justify-between gap-4', children: [
    jsxs('div', { children: [jsx('div', { className: 'font-medium', children: label }), jsx('p', { className: muted, children: description })] }),
    jsx(Switch, { 'aria-label': label, checked, onCheckedChange, disabled }),
  ] });
}

function chooseSpace(choices, draft, edit, search, setSearch) {
  const query = search.toLowerCase().trim();
  const matches = choices.filter((row) => `${row.name} ${row.key}`.toLowerCase().includes(query));
  return jsxs('div', { className: compactGrid, children: [
    field('Filter spaces', 'Search by space name or key.', search, setSearch),
    jsx('p', { role: 'status', className: muted, children: matches.length ? `${matches.length} matching spaces` : 'No matching spaces.' }),
    jsx('div', { role: 'group', 'aria-label': 'Current spaces', className: 'grid gap-2', children: matches.map((row) =>
      jsxs('label', { className: 'flex items-center gap-2 rounded-md border border-(--ui-stroke-secondary) p-3 text-sm',
        children: [jsx('input', { type: 'radio', name: 'central-brain-space', style: { accentColor: 'var(--ui-accent)' },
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
  return details(rows);
}

function recovery(state, status, fields) {
  const text = { connected: 'Confluence read connection verified',
    service_selection: 'Choose a provisioned service account',
    unavailable: 'Connection status unavailable', loading: 'Checking connection…' };
  const reason = status?.reason;
  return jsxs('div', { className: 'grid gap-4', children: [jsx('p', { role: 'status', className: 'font-medium', children: text[state] }),
    reason && jsx('p', { children: reason === 'legacy_connector_removed'
      ? 'The legacy connector was removed. Choose a provisioned service account.' : `Reason: ${reason}` }),
    status?.writing_paused && alert(writingPaused),
    jsx('p', { className: muted, children: connectionHelp }), fields,
  ] });
}

function serviceFields(identities, label, identity, setIdentity, site, setSite, busy) {
  const id = 'central-brain-identity';
  return jsxs('div', { className: 'grid gap-4', children: [
    fieldGroup('Service account', id, 'Choose an identity provisioned for this Hermes agent.',
      jsxs(Select, { value: identity, onValueChange: setIdentity, disabled: busy, children: [
        jsx(SelectTrigger, { id, className: 'w-full border-(--ui-stroke-secondary)', 'aria-describedby': `${id}-help`,
          children: jsx(SelectValue, { placeholder: 'Select an identity' }) }),
        jsx(SelectContent, { children: identities.map((key) => jsx(SelectItem, { value: key, children: label(key) }, key)) }),
      ] })),
    field('Canonical Confluence site', 'Enter the HTTPS site URL without a wiki path.', site, setSite),
  ] });
}

function stepper(flow, state) {
  return jsx('ol', { 'aria-label': 'Setup steps', className: 'flex flex-wrap gap-2', children: flow.map((step, index) => {
    const current = state === step;
    return jsxs('li', { 'aria-current': current ? 'step' : undefined,
      className: `rounded-md px-2 py-1 text-xs ${current ? 'bg-muted font-semibold' : 'text-(--ui-text-secondary)'}`,
      children: [`${index + 1}. `, step],
    }, step);
  }) });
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

export function Wizard({ ctx, onClose, overview, banner }) {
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

  if (saved) return jsxs('section', { className: page, children: [
    banner,
    jsx('h2', { className: pageTitle, ref: heading, tabIndex: -1, children: saved === 'saved' ? 'Saved' : 'Save unconfirmed' }),
    jsx('p', { role: 'status', children: saved === 'saved'
      ? 'Restart any running gateway and start a new session.' : 'Check the result without repeating Apply.' }),
    error && alert(error),
    jsx('footer', { className: footer, children: saved === 'saved'
      ? button('Done', () => onClose ? onClose(false) : host.navigate('/settings'), busy, 'default')
      : button('Check result', reconcile, busy, 'default') }),
  ] });

  const missing = active.current?.pluginMissing;
  const content = {
    Connection: () => missing ? jsx(MissingPluginNotice, { ctx }) : recovery(connection, active.current,
      serviceFields(identities, label, identity, setIdentity, site, setSite, busy)),
    Space: () => jsxs('div', { className: 'grid gap-4', children: [jsx('p', { className: muted, children: label(identity) }),
      !busy && !error && chooseSpace(choices, draft, edit, search, setSearch)] }),
    Automation: () => jsxs('div', { className: 'grid gap-4', children: [
      toggle('Auto-Recall', 'Search the selected space on primary user turns and add verified source links when found.', draft.recall, (value) => edit('recall', value)),
      toggle('Auto-Write', 'Search related facts and submit a sanitized brief to the authorized writer.', draft.auto_write,
          (value) => edit('auto_write', value)),
    ] }),
    'Recall model': () => draft.recall || draft.auto_write ? jsxs('div', { className: 'grid gap-4', children: [
      modelFields('Recall model', draft.ranker, (value) => edit('ranker', value)),
      draft.auto_write && modelFields('Writer model', draft.writer, (value) => edit('writer', value)),
    ] }) : jsx('p', { children: 'No model is needed when both automations are off.' }),
    Nodes: () => jsxs('div', { className: 'grid gap-2', children: [
      ...nodes.slice(0, expanded ? nodes.length : 3).map((name) => field(`${name} parent page ID`,
        'Leave blank if this node should not receive automatic writes.', draft.nodes[name] ?? '',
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
  const back = () => { setChecked(null); setError(''); setState(flow[position - 1]); };
  const cancel = () => dirty ? setConfirm(true) : discard();
  const mainAction = position === 0
    ? !missing && button('Use service account', connect, busy || !identity || !site.trim(), 'default')
    : button(state === 'Review' ? 'Apply' : 'Continue', following, stopped || confirm, 'default');
  return jsx('section', { className: scrollPage, children: jsxs('div', { className: page, children: [
    banner,
    jsx('h2', { className: pageTitle, children: 'Central Brain setup' }),
    stepper(flow, state),
    jsxs('section', { className: card, 'aria-busy': busy, children: [
      jsx('h3', { className: sectionTitle, ref: heading, tabIndex: -1, children: `Step ${position + 1} of ${flow.length} · ${state}` }),
      jsx('fieldset', { className: 'min-w-0', disabled: busy, children: content[state]() }),
      busy && jsx('p', { role: 'status', className: muted, children: 'Working…' }),
      error && alert(error),
      state === 'Space' && error && jsx('div', { children: button('Retry spaces', loadSpaces, busy) }),
      confirm && jsxs('div', { role: 'group', 'aria-label': 'Discard draft?', className: card, children: [
        jsx('p', { children: 'Discard unsaved changes?' }),
        jsxs('div', { className: wrap, children: [
          button('Keep editing', () => setConfirm(false)), button('Discard draft', discard, false, 'destructive'),
        ] }),
      ] }),
      jsxs('footer', { className: footer, children: [
        position === 0 && button('Refresh', () => refresh(), busy),
        button('Cancel', cancel, busy || confirm, 'ghost'),
        button('Back', back, busy || position === 0),
        mainAction,
      ] }),
    ] }),
    jsx('p', { className: muted, children: 'Terminal alternative: hermes memory setup central-brain' }),
  ] }) });
}

function externalLink(ctx, url, label) {
  return jsx('a', { href: url, target: '_blank', rel: 'noreferrer',
    onClick: (event) => {
      event.preventDefault();
      return ctx.os.openExternal(url).catch(() => false);
    },
    className: 'break-words text-(--ui-accent) underline underline-offset-2', children: label }, url);
}

function overviewRows(data, ctx) {
  const model = (target) => target ? `${target.provider} / ${target.model}` : 'None';
  return [
    ['Account', data.account.name ? `${data.account.name} (${data.account.type})` : data.account.type],
    ['Site URL', externalLink(ctx, data.site, data.site)],
    ['Space', externalLink(ctx, data.space.url, data.space.name ? `${data.space.name} (${data.space.key})` : data.space.key)],
    ['Ranker model', model(data.ranker)], ['Writer model', model(data.writer)],
  ];
}

function details(rows) {
  return jsx('dl', { className: 'grid text-sm', children: rows.map(([title, value]) =>
    jsxs('div', { className: 'grid grid-cols-2 gap-3 border-t border-(--ui-stroke-secondary) py-2', children: [
      jsx('dt', { className: 'break-words text-(--ui-text-secondary)', children: title }),
      jsx('dd', { className: 'min-w-0 break-words font-medium', children: value }),
    ] }, title)) });
}

function metrics(data) {
  const count = (value) => value.total ?? `Unavailable (${value.reason})`;
  const rows = [['Pages written by Central Brain', jsxs('div', { children: [
    jsx('span', { children: count(data.managed_pages) }),
    jsx('small', { className: `block font-normal ${muted}`, children: 'since the plugin was set up' }),
  ] })], ['Observation pages', count(data.observations)],
  ['All pages in space', count(data.space_pages ?? { reason: 'count_not_supported' })]];
  return jsx('dl', { className: compactGrid, style: columns,
    children: rows.map(([title, value]) => jsxs('div', { className: tile, children: [
      jsx('dt', { className: muted, children: title }),
      jsx('dd', { className: 'break-words text-lg font-semibold tabular-nums', children: value }),
    ] }, title)),
  });
}

function featureCards(features) {
  const rows = [
    ['Auto-Recall', 'Searches the selected space on primary user turns and adds verified source links when found.', features.recall],
    ['Auto-Write', 'Publishes eligible, validated findings under mapped parent pages and verifies the result.', features.auto_write],
    ['Memory mirror', 'Publishes eligible writes to Hermes built-in memory as managed pages in Confluence. Requires hub opt-in and Auto-Write.',
      features.auto_write === true && features.memory_mirror_opt_in === true],
  ];
  return jsx('section', { 'aria-label': 'Saved automation settings', className: compactGrid, style: columns,
    children: rows.map(([title, description, enabled]) => {
      const state = enabled ? 'On' : 'Off';
      return jsxs('div', { className: tile, children: [
        jsx('h3', { className: 'font-medium', children: title }),
        jsx(Badge, { className: 'justify-self-start', variant: enabled ? 'success' : 'muted',
          'aria-label': `${title}: ${state}`, children: state }),
        jsx('p', { className: muted, children: description }),
      ] }, title);
    }),
  });
}

async function loadBanner(ctx) {
  try {
    const { webp } = await ctx.rest('/setup/header', { timeoutMs: 5000 });
    if (webp) return `data:image/webp;base64,${webp}`;
  } catch { /* The artwork is optional on older agents. */ }
  return '';
}

function isMethodNotFound(error) {
  // Electron's invoke() can discard the JSON-RPC code but preserve the message.
  return error?.code === -32601
    || (typeof error?.message === 'string' && /method not found|-32601|unknown method/i.test(error.message));
}

async function loadActivity(ctx) {
  const data = await ctx.rest('/setup/activity', { timeoutMs: 12000 });
  if (data.history_binding && data.history.status === 'unavailable' && !document.hidden) {
    try {
      const history = await host.request('plugin.central-brain.activity', { binding: data.history_binding }, 10_000);
      return { ...data, history };
    } catch (error) {
      if (isMethodNotFound(error)) return { ...data, history: { status: 'not_started' } };
    }
  }
  return data;
}

function createActivityFeed(ctx) {
  const listeners = new Set();
  let data = null;
  let cancelPoll;
  let removeVisibility;
  let pending = false;
  async function poll() {
    if (document.hidden || pending) return;
    pending = true;
    try { data = await loadActivity(ctx); }
    catch (error) { data = { connection: requestFailure(error).pluginMissing ? 'missing' : 'error' }; }
    pending = false;
    if (listeners.size) {
      for (const receive of listeners) receive(data);
      if (!document.hidden) cancelPoll = ctx.setTimeout(poll, activityInterval);
    }
  }
  function visibility() {
    cancelPoll?.();
    void poll();
  }
  return (receive) => {
    listeners.add(receive);
    receive(data);
    if (listeners.size === 1) {
      removeVisibility = ctx.addEventListener(document, 'visibilitychange', visibility);
      void poll();
    }
    return () => {
      listeners.delete(receive);
      if (listeners.size) return false;
      removeVisibility();
      cancelPoll?.();
      return true;
    };
  };
}

function useActivity(ctx, scope, enabled = true) {
  const [data, setData] = useState(null);
  useEffect(() => {
    if (!enabled) return;
    const feeds = activityFeeds.get(ctx) ?? new Map();
    activityFeeds.set(ctx, feeds);
    const subscribe = feeds.get(scope) ?? createActivityFeed(ctx);
    feeds.set(scope, subscribe);
    const unsubscribe = subscribe(setData);
    return () => { if (unsubscribe()) feeds.delete(scope); };
  }, [ctx, scope, enabled]);
  return data;
}

function recallSummary(recall) {
  if (recall.status === 'no_match') return 'no matching pages';
  if (recall.reason && ['skipped', 'privacy_skip', 'unavailable'].includes(recall.status)) {
    const label = recall.status === 'privacy_skip' ? 'skipped' : recall.status;
    return `${label} (${recall.reason})`;
  }
  return recall.status === 'hits' ? `${recall.count} ${recall.count === 1 ? 'hit' : 'hits'}` : recall.status;
}

function writeSummary(write) {
  const unsaved = write.source === 'auto_observe' && write.reason === 'brief_missing';
  const result = unsaved ? 'nothing saved' : write.result === 'handed_over' ? 'handed over' : write.result;
  return `${write.source}: ${result} (${reasonText(write.reason)})`;
}

function saveError(failure) {
  if (!failure) return 'None recorded';
  const text = reasonText(failure.reason);
  return `${localActivityTime(failure.time)} · ${text === failure.reason ? text : `${text} (${failure.reason})`}`;
}

function stuckRow(label, rows = []) {
  const shown = rows.slice(0, 10).map(({ card, reason }) => `${card} (${reasonText(reason)})`);
  if (rows.length > shown.length) shown.push(`${rows.length - shown.length} more`);
  return shown.length ? [[label, shown.join(', ')]] : [];
}

function savingRows(delivery, link = (_url, text) => text) {
  if (!delivery) return [];  // An older agent does not report it.
  if (delivery.waiting === null) return [['Saving status', 'Unavailable']];
  const success = delivery.last_success;
  return [['Last saved', success ? link(success.url, localActivityTime(success.time)) : 'Nothing recorded yet'],
    ['Last save error', saveError(delivery.last_failure)], ['Waiting to be saved', delivery.waiting],
    ...stuckRow('Overdue', delivery.overdue), ...stuckRow('Declined', delivery.declined),
    ...(delivery.held ? [['On hold', delivery.held]] : []), ...(delivery.left_out ? [['Left out', delivery.left_out]] : []),
    ...(delivery.old ? [['Altbestand', delivery.old]] : [])];
}

function localActivityTime(timestamp) {
  return new Date(timestamp).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
}

function connectionLabel(data) {
  const labels = { connected: savingLabels[data?.delivery?.state] ?? 'Connected', unconfigured: 'Setup required', error: 'Unavailable' };
  return data === null ? 'Checking connection' : labels[data.connection];
}

const compactCount = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });

function displayCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function chipCount(value) {
  return value === null ? '?' : compactCount.format(value).replace('K', 'k');
}

function BrainChip({ ctx, scope }) {
  const data = useActivity(ctx, scope);
  const [open, setOpen] = useState(false);
  const missing = data?.connection === 'missing';
  const connected = data?.connection === 'connected';
  const historyStatus = data?.history?.status;
  const available = historyStatus === 'available';
  const recall = available && data.history.recalls[0];
  const write = available && data.history.writes[0];
  const noHistory = historyStatus === 'not_started' ? historyNotStarted : 'Unavailable';
  const written = displayCount(data?.managed_pages?.total);
  const observations = data?.observations;
  const observationCount = displayCount(observations?.total);
  const countsAvailable = written !== null && observationCount !== null;
  const newest = observationCount === 0 ? 'None' : observations?.newest ? localActivityTime(observations.newest) : 'Not loaded';
  const connection = connectionLabel(data);
  const counts = [`Pages written: ${written ?? 'Not loaded'}`, `Observation pages: ${observationCount ?? 'Not loaded'}`];
  const details = missing ? ['Central Brain is not enabled for this agent profile']
    : [`Connection: ${connection}`, ...savingRows(data?.delivery).map((row) => row.join(': ')), ...counts,
    `Newest observation: ${newest}`,
    `Last recall: ${recall ? `${localActivityTime(recall.time)} · ${recallSummary(recall)}` : available ? 'No recalls since setup' : noHistory}`,
    // Skips and hand-offs count here too, so this line is no proof that anything was saved.
    ...(write ? [`Last activity: ${localActivityTime(write.time)}`, writeSummary(write)]
      : [`Last activity: ${available ? 'No writes since setup' : noHistory}`])];
  const saving = data?.delivery?.state;
  const dotColor = missing ? 'var(--ui-text-quaternary)'
    : !connected || saving === 'failing' ? 'var(--ui-red)'
    : countsAvailable && !['unproven', 'unknown'].includes(saving) ? 'var(--ui-success)' : 'var(--ui-status-warning, #d97706)';
  // Tip portals outside the bar and supplies the tooltip role, ARIA linkage, focus and Escape handling.
  return jsx(Tip, { side: 'top', boundary: 'viewport', delayDuration: 0, open, onOpenChange: setOpen,
    'aria-label': details.join('; '), label: details.map((line) => jsx('div', { children: line }, line)),
    children: jsxs('button', { type: 'button', 'aria-label': missing ? details[0] : ['Brain', connection, ...counts].join(', '),
      title: open ? undefined : details.join('\n'), 'data-connection': connected ? 'connected' : 'unavailable',
      className: 'whitespace-nowrap rounded px-1.5 text-xs font-medium',
      onMouseEnter: () => setOpen(true), onMouseLeave: () => setOpen(false),
      onClick: () => host.navigate(pluginSettingsHref('central-brain', 'setup')), children: [
        jsx('span', { 'aria-hidden': true, style: { display: 'inline-block', width: 8, height: 8, borderRadius: '50%',
          marginInlineEnd: 6, verticalAlign: 'middle', backgroundColor: dotColor } }),
        missing ? 'Brain' : `Brain ${chipCount(written)} · ${chipCount(observationCount)}`,
      ] }),
  });
}

function activityList(title, rows, empty, render) {
  return jsxs('div', { className: compactGrid, children: [
    jsx('h4', { className: 'font-medium', children: title }),
    rows.length ? jsx('ul', { className: 'grid gap-2 text-sm', 'aria-label': title, children: rows.map(render) })
      : jsx('p', { className: muted, children: empty }),
  ] });
}

function recentActivity(data, ctx) {
  const history = data?.history;
  const historyStatus = history?.status;
  const observations = data?.observations;
  const empty = historyStatus === 'not_started' ? historyNotStarted
    : historyStatus !== 'available' ? historyUnavailable
    : history.no_activity_since_setup ? 'No activity recorded since setup' : historyEmpty;
  const pageEmpty = observations?.total === 0 ? 'No observation pages' : 'Observation pages are unavailable';
  return jsxs('section', { className: card, children: [
    jsx('h3', { className: sectionTitle, children: 'Recent activity' }),
    activityList('Recent recalls', history?.recalls ?? [], empty, (entry, index) => jsxs('li', { children: [
      `${localActivityTime(entry.time)} · ${recallSummary(entry)}`,
      jsx('div', { className: wrap, children: entry.hits.map((hit) => externalLink(ctx, hit.url, hit.title)) }),
    ] }, index)),
    activityList('Recent writes', history?.writes ?? [], empty, (entry, index) => jsxs('li', { children: [
      `${localActivityTime(entry.time)} · ${writeSummary(entry)}`,
      entry.url && jsx('div', { children: externalLink(ctx, entry.url, `Page ${entry.page_id}`) }),
    ] }, index)),
    activityList('Recent observation pages', observations?.pages ?? [], pageEmpty, (entry) => jsxs('li', { children: [
      jsxs('div', { className: wrap, children: [externalLink(ctx, entry.url, entry.title),
        entry.managed && jsx(Badge, { variant: 'muted', children: 'by Central Brain' })] }),
      jsx('div', { className: muted, children: `Page ${entry.id} · Created ${localActivityTime(entry.created)} · Modified ${localActivityTime(entry.modified)}` }),
    ] }, entry.id)),
  ] });
}

export function AutoObserveSetting({ ctx, enabled, refresh }) {
  const [status, setStatus] = useState('');
  async function save(next) {
    setStatus('saving');
    try {
      const reply = await actions(ctx)('auto-observe', { enabled: next });
      if (reply.result !== 'saved' || reply.enabled !== next) throw new Error('Save unconfirmed');
      refresh();
    } catch {
      setStatus('failed');
    }
  }
  return jsxs('section', { className: card, children: [
    toggle('Auto-Observe', 'Send only sanitized findings from this profile to Brain. Switched off, findings that have no card yet '
      + 'stay on this computer. They are sent as soon as it is switched on again.', enabled, save, status === 'saving'),
    status === 'failed' && alert('Auto-Observe change could not be confirmed. Refresh or try again.'),
  ] });
}

export function Settings({ ctx, scope = '' }) {
  const [data, setData] = useState(null);
  const [header, setHeader] = useState('');
  const bannerRequest = useRef(null);
  const [attempt, setAttempt] = useState(0);
  const [editing, setEditing] = useState(false);
  const [cleanupUnconfirmed, setCleanupUnconfirmed] = useState(false);
  const activity = useActivity(ctx, scope, data?.configured === true && !editing);
  useEffect(() => {
    let current = true;
    bannerRequest.current ??= loadBanner(ctx);
    void bannerRequest.current.then((src) => { if (current) setHeader(src); });
    return () => { current = false; };
  }, [ctx]);
  useEffect(() => {
    let current = true;
    async function load() {
      try {
        const summary = await ctx.rest('/setup/overview', { timeoutMs: 12000 });
        if (!current) return;
        setData(summary);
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
  const banner = header && jsx('img', { src: header, alt: '', width: 1200, height: 600,
    className: 'h-auto w-full rounded-lg' });
  if (editing) return jsx(Wizard, { ctx, onClose: closeWizard, overview: data, banner });
  if (data?.configured === false) return jsx(Wizard, { ctx, banner });
  const delivery = activity?.delivery ?? data?.delivery;
  const [status, variant] = data === null ? ['Checking connection…', 'muted']
    : data.connection === 'connected' ? [savingLabels[delivery?.state] ?? 'Connected',
      delivery?.state === 'failing' ? 'destructive' : savingLabels[delivery?.state] ? 'muted' : 'success']
    : data.pluginMissing ? [missingPluginLabel, 'muted'] : ['Connection failed', 'destructive'];
  return jsx('section', { className: scrollPage, children: jsxs('div', { className: page, children: [
    jsxs('header', { className: compactGrid, children: [
      banner,
      jsx('h2', { className: pageTitle, children: 'Central Brain' }),
      jsx('p', { className: muted, children: intro }),
    ] }),
    data?.configured && featureCards(data.features),
    typeof data?.features?.auto_observe === 'boolean' && jsx(AutoObserveSetting, {
      ctx, enabled: data.features.auto_observe, refresh,
    }),
    jsxs('section', { className: card, children: [
      jsxs('div', { className: 'flex flex-wrap items-center justify-between gap-2', children: [
        jsx('h3', { className: sectionTitle, children: 'Connection' }),
        jsx('div', { role: 'status', children: jsx(Badge, { variant, children: status }) }),
      ] }),
      data?.pluginMissing && jsx(MissingPluginNotice, { ctx }),
      cleanupUnconfirmed && alert('Draft cleanup on the server could not be confirmed.'),
      data?.reason && jsx('p', { className: muted, children: `Reason: ${data.reason}` }),
      data?.auto_write_block_reason && alert(`Automatic writing is blocked (${data.auto_write_block_reason}).`),
      data?.writing_paused && alert(writingPaused),
      delivery?.state === 'failing' && alert(savingFails),
      data?.configured && details([...savingRows(delivery, (url, text) => externalLink(ctx, url, text)), ...overviewRows(data, ctx)]),
      jsxs('footer', { className: footer, children: [
        data?.configured && button('Change setup', () => setEditing(true), false, 'default'),
        button('Refresh', refresh, data === null),
      ] }),
    ] }),
    data?.configured && jsxs('section', { className: card, children: [
      jsx('h3', { className: sectionTitle, children: 'Page counts' }),
      metrics(data),
    ] }),
    data?.configured && recentActivity(activity, ctx),
    jsxs('nav', { 'aria-label': 'Documentation', className: card, children: [
      jsx('h3', { className: sectionTitle, children: 'Documentation' }),
      jsx('div', { className: wrap, children: ['README.md', 'RECALL.md', 'OBSERVATION-WRITER.md']
        .map((file) => externalLink(ctx, docsRoot + file, file)) }),
    ] }),
  ] }) });
}

function ScopedView({ ctx, component }) {
  const profile = useValue(host.state.profile);
  const backend = useValue(host.state.connectionId);
  const scope = `${backend}:${profile}`;
  return jsx(component, { ctx, scope }, scope);
}

export default {
  id: 'central-brain', name: 'Central Brain',
  description: 'Overview and setup for the shared Confluence memory.',
  register(ctx) {
    ctx.register({ id: 'brain', area: STATUSBAR_AREAS.right, order: 120,
      render: () => jsx(ScopedView, { ctx, component: BrainChip }) });
    ctx.registerSettingsPage({ id: 'setup', title: 'Central Brain', icon: 'database',
      render: () => jsx(ScopedView, { ctx, component: Settings }) });
  },
};
