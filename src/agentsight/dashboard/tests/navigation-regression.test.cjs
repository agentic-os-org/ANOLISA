const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');

const {
  ALL_CAPABILITIES,
  HEALTH_PATH,
  LOCAL_DEFAULT_PATH,
  NAV_ROUTES,
  OBSERVABILITY_PATH,
  defaultPath,
  pathAllowed,
  savingsRouteKey,
} = require(process.env.AGENTSIGHT_NAVIGATION_BUILD);

const readSource = (relativePath) => readFileSync(join(process.cwd(), relativePath), 'utf8');

const EVERY_CAPABILITY = [...ALL_CAPABILITIES];
const without = (...dropped) => EVERY_CAPABILITY.filter((capability) => !dropped.includes(capability));

// ── Landing page (#2723) ─────────────────────────────────────────────────────

test('a fresh visit lands on the Agent dashboard', () => {
  assert.equal(HEALTH_PATH, '/health');
  assert.equal(defaultPath(EVERY_CAPABILITY), HEALTH_PATH);
  assert.equal(defaultPath(['agent_health', 'agent_observability']), HEALTH_PATH);
});

test('the landing page falls back to Agent observability, then to the nav order', () => {
  assert.equal(OBSERVABILITY_PATH, '/observability');
  assert.equal(defaultPath(without('agent_health')), OBSERVABILITY_PATH);
  assert.equal(defaultPath(['agent_observability', 'settings']), OBSERVABILITY_PATH);
  // No health and no observability: the first advertised page in nav order.
  assert.equal(defaultPath(without('agent_health', 'agent_observability')), '/sessions');
  assert.equal(defaultPath(['atif', 'skills']), '/skills');
  assert.equal(defaultPath(['settings']), '/settings');
});

test('a capability set advertising no page still gets a landing path', () => {
  // The one documented exception to "the landing path is guard-accepted": an
  // empty set advertises nothing to render, so the fallback is a redirect
  // target rather than a page the guard lets through. Both servers seed every
  // capability list with `sessions`, so production never reaches it — pin it
  // anyway, so the exception stays a stated one instead of a silent gap.
  assert.equal(defaultPath([]), LOCAL_DEFAULT_PATH);
  assert.equal(pathAllowed(LOCAL_DEFAULT_PATH, []), false);
});

test('the landing path is always one the capability guard accepts', () => {
  // A redirect target the guard rejects would bounce between the two forever.
  // `[]` is not listed here: it is the documented exception, asserted above.
  const advertised = [
    EVERY_CAPABILITY,
    without('agent_health'),
    without('agent_health', 'agent_observability'),
    ['agent_observability'],
    ['sessions'],
    ['enforcement'],
    ['settings'],
  ];
  for (const capabilities of advertised) {
    const target = defaultPath(capabilities);
    assert.ok(
      pathAllowed(target, capabilities),
      `landing path ${target} is not allowed for ${JSON.stringify(capabilities)}`,
    );
  }
});

// ── Capability guard ─────────────────────────────────────────────────────────

test('the bare root renders no page of its own', () => {
  // It only redirects, so it is reachable whatever the capabilities are; the
  // redirect target is capability-checked in its own right.
  assert.equal(pathAllowed('/', EVERY_CAPABILITY), true);
  assert.equal(pathAllowed('/', []), true);
  assert.ok(NAV_ROUTES.every((route) => route.path !== '/'));
});

test('resource alerts stay off local viewers without process sampling', () => {
  assert.equal(pathAllowed('/resources', ['agent_health', 'sessions']), false);
  assert.equal(pathAllowed('/resources', ['resource_anomalies']), true);
  assert.match(readSource('src/App.tsx'), /<Route path="\/resources" element=\{<ResourceAnomaliesPage \/>\} \/>/);
});

test('every nav entry keeps its capability gate, sub-paths included', () => {
  for (const route of NAV_ROUTES) {
    assert.equal(pathAllowed(route.path, EVERY_CAPABILITY), true, route.path);
    assert.equal(pathAllowed(route.path, without(route.capability)), false, route.path);
    assert.equal(pathAllowed(`${route.path}/detail`, EVERY_CAPABILITY), true, route.path);
    assert.equal(pathAllowed(`${route.path}/detail`, without(route.capability)), false, route.path);
  }
});

test('a route does not claim a sibling path that shares its prefix', () => {
  // `startsWith('/audit')` used to gate '/auditorium' too. No route owns it,
  // so it falls through to the router's catch-all redirect either way.
  assert.equal(pathAllowed('/auditorium', without('system_audit')), true);
  assert.equal(pathAllowed('/settingsx', without('settings')), true);
});

test('a path no nav entry owns is left to the router catch-all', () => {
  assert.equal(pathAllowed('/nope', EVERY_CAPABILITY), true);
  assert.equal(pathAllowed('/login', EVERY_CAPABILITY), true);
});

test('the nav model covers every capability the dashboard advertises', () => {
  assert.equal(NAV_ROUTES.length, EVERY_CAPABILITY.length);
  assert.equal(new Set(NAV_ROUTES.map((route) => route.capability)).size, EVERY_CAPABILITY.length);
  assert.equal(new Set(NAV_ROUTES.map((route) => route.path)).size, NAV_ROUTES.length);
});

test('a new savings link resets the query snapshot even on the same route', () => {
  const query = '?session_id=A&start=100&end=200&agent=alpha';
  const key = savingsRouteKey(query);
  for (const [name, value] of Object.entries({ session_id: 'B', start: '110', end: '210', agent: 'beta' })) {
    const params = new URLSearchParams(query);
    params.set(name, value);
    assert.notEqual(savingsRouteKey(params.toString()), key, name);
  }
  assert.notEqual(savingsRouteKey(''), key);
  // Equivalent links should keep the user's current selection for CSV export.
  assert.equal(savingsRouteKey('?agent=alpha&end=200&start=100&session_id=A&extra=1'), key);
  assert.match(readSource('src/App.tsx'), /<TokenSavingsPage key=\{savingsRouteKey\(location\.search\)\}/);
});

// ── Wiring (the pure functions above cannot see the router) ──────────────────

test('App.tsx redirects the bare root and serves observability at its own path', () => {
  const source = readSource('src/App.tsx');

  assert.match(source, /<Route path="\/" element=\{<Navigate to=\{fallbackPath\} replace \/>\} \/>/);
  assert.match(source, /<Route path=\{OBSERVABILITY_PATH\} element=\{<ConversationList \/>\} \/>/);
  assert.match(source, /<Route path=\{HEALTH_PATH\} element=\{<AgentHealthPage \/>\} \/>/);
  // The root must no longer render a page conditionally on a capability.
  assert.doesNotMatch(source, /capabilities\.includes\('agent_observability'\)/);
});

test('the offline capability default is derived from the nav model', () => {
  const source = readSource('src/App.tsx');

  assert.match(source, /const DEFAULT_CAPABILITIES: AppCapability\[\] = \[\.\.\.ALL_CAPABILITIES\];/);
});

test('NavBar renders the shared nav model instead of keeping its own copy', () => {
  const source = readSource('src/components/NavBar.tsx');

  assert.match(source, /NAV_ROUTES/);
  assert.doesNotMatch(source, /labelKey: 'nav\./);
  assert.doesNotMatch(source, /path: '\//);
});

// ── Enforcement evidence link (#9240) ────────────────────────────────────────

test('the enforcement page only links to audit evidence it can show', () => {
  const source = readSource('src/pages/RiskEnforcementPage.tsx');

  // A constant `#/audit` promised an evidence chain and delivered an empty
  // System Audit whenever the violation list held only file-deletion hits,
  // which carry no case to open.
  assert.ok(
    !source.includes('href="#/audit"'),
    'the header must not send operators to a bare audit route',
  );
  assert.ok(
    source.includes('href={`#/audit?case_id=${firstViolationCaseId}`}'),
    'the header link must deep-link to the correlated case',
  );
  assert.ok(
    source.includes('{firstViolationCaseId && ('),
    'the header link must be conditional on a case existing',
  );
});

test('the audit page honours the case deep link the enforcement page emits', () => {
  // Otherwise hiding the bare link while emitting an unhandled query string
  // would only move the dead end one click further.
  const source = readSource('src/pages/SystemAuditPage.tsx');

  assert.ok(
    source.includes("searchParams.get('case_id')"),
    'the audit page must open the case named by the deep link',
  );
});
