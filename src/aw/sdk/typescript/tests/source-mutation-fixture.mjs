import { configuration, serviceFixture } from "./service-fixture.mjs";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { LanguageSource } from "../src/sources.mjs";

export const BINARY = process.env.AW_TEST_BINARY;

const PROVIDER_SCRIPT = `import json, sys
from pathlib import Path
LOG = Path(sys.argv[1])
r = json.load(sys.stdin)
out = {'api_version': r['api_version'], 'request_id': r['request_id'], 'status': 'ok'}
if r['method'] == 'describe':
    out['operations'] = [
        {'name':'approval','events':['tool.before'],'effects':['ask']},
        {'name': 'rewrite', 'events': ['tool.before'], 'effects': ['replace_input']},
        {'name': 'guard', 'events': ['input.submit', 'tool.before'], 'effects': ['observe', 'block']},
        {'name': 'filter', 'events': ['tool.after'], 'effects': ['observe', 'replace_result']},
    ]
elif r['method'] == 'invoke':
    ev = r['event']
    op = r['operation']
    out['input_digest'] = r['input_digest']
    with LOG.open('a', encoding='utf-8') as fh:
        tool = ev.get('tool', {})
        fh.write(json.dumps({'event': ev['name'], 'op': op, 'tool': tool.get('name'),
                             'input': tool.get('input'), 'callId': tool.get('call_id')}) + '\\n')
    if op == 'approval':
        out['effects'] = [{'type':'ask','reason_code':'confirm_tool','text':'Review this call'}]
    elif op == 'rewrite':
        inp = dict(ev['tool']['input'])
        cmd = inp.get('command')
        if isinstance(cmd, str) and cmd.startswith('raw:'):
            inp['command'] = 'safe:' + cmd[4:]
            out['effects'] = [{'type': 'replace_input', 'input': inp}]
        elif isinstance(cmd, str) and cmd.startswith('rewrite-to-deny'):
            inp['command'] = 'blocked'
            out['effects'] = [{'type': 'replace_input', 'input': inp}]
        else:
            out['effects'] = []
    elif op == 'guard':
        deny = (
            ev.get('input', {}).get('text') == 'deny'
            or ev.get('tool', {}).get('input', {}).get('command') == 'blocked'
        )
        out['effects'] = [{'type': 'block', 'reason_code': 'policy_denied'}] if deny else []
    elif op == 'filter':
        proj = ev['tool'].get('result_projection') or {}
        text = proj.get('text', '')
        if 'FAULT' in text:
            sys.stderr.write('simulated scanner failure\\n')
            sys.exit(1)
        if 'SECRET' in text:
            out['effects'] = [{'type': 'replace_result', 'text': text.replace('SECRET', '[REDACTED]')}]
        else:
            out['effects'] = []
print(json.dumps(out))
`;

export async function startPolicy(root, name, events, providers, { sdk, explicitHooks } = {}) {
  const state = path.join(root, "s");
  mkdirSync(state, { mode: 0o700 });
  const config = configuration(name, events, { state, providers, budget: 4000, adapter: "sdk", sdk });
  if (explicitHooks) config.spec.execution.explicit_hooks = true;
  const file = path.join(root, "aw.json");
  const content = JSON.stringify(config);
  writeFileSync(file, content, { mode: 0o600 });
  const service = serviceFixture(file, state);
  await service.start();
  return { ...service, config: JSON.parse(content) };
}

export async function startAwService(root, {
  approvals = false, logicalRewrite = false, observeOnly = false, explicitHooks = false, sdk,
} = {}) {
  const provider = path.join(root, "provider.py");
  const logPath = path.join(root, "provider.jsonl");
  writeFileSync(provider, PROVIDER_SCRIPT);
  const providers = {
    p: {
      protocol: "aw-provider/v1alpha2",
      transport: { type: "stdio", location: "agent", argv: ["python3", provider, logPath] },
      timeout_ms: 2000,
      max_output_bytes: 65536,
      config: {},
    },
  };
  const step = (id, operation, effects, on_error = "block") => ({
    id, provider: "p", operation, effects, on_error,
  });
  const required = (...steps) => ({ enabled: true, required: true, steps });
  const guard = step("g", "guard", ["observe", "block"]);
  const rewrite = step("rw", "rewrite", ["replace_input"]);
  let events = {
    "input.submit": required(guard),
    "tool.before": required(rewrite, guard),
    "tool.after": required(step("flt", "filter", ["observe", "replace_result"], "withhold_result")),
  };
  if (approvals) {
    const ask = step("ask", "approval", ["ask"]);
    const before = logicalRewrite ? required(rewrite, ask) : required(ask, rewrite);
    events = {
      "tool.before": { ...before, budget_ms: 800, approval_timeout_ms: 5000 },
      "permission.request": {
        enabled: true, match: { tools: ["native:sdk:Shell"] }, approval_timeout_ms: 500, steps: [],
      },
    };
  }
  if (observeOnly) {
    events = {
      "tool.before": { enabled: true, steps: [step("observe", "guard", ["observe"], "report")] },
    };
  }
  const service = await startPolicy(root, "layer1-mutation-js", events, providers, { sdk, explicitHooks });
  return { ...service, logPath };
}

export async function mutationFixture(t, options) {
  const root = mkdtempSync("/tmp/aw-mutation-");
  let service;
  t.after(async () => {
    try {
      await service?.stop();
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
  service = await startAwService(root, options);
  return { root, service, config: service.config };
}

export function mutationSource(endpoint, options) {
  return LanguageSource.create({
    endpoint,
    target: "app",
    availability: "required",
    replaceInput: true,
    replaceResult: true,
    withholdResult: true,
    ...options,
  });
}

export function readProviderLog(logPath) {
  if (!existsSync(logPath)) return [];
  return readFileSync(logPath, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line));
}
