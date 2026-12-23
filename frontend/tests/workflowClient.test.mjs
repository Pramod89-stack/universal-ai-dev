import test from 'node:test';
import assert from 'node:assert/strict';
import { createWorkflowClient } from '../src/workflowClient.js';

test('planning never triggers execution; approvals and execution are separate calls', async () => {
  const calls = [];
  const client = createWorkflowClient(async (url, init) => { calls.push({ url, init }); return {}; });
  await client.create({ request: 'Add feature', project_id: 4 });
  await client.generatePlan(9, { provider: 'gemini', consent_to_provider: true });
  assert.deepEqual(calls.map(c => c.url), ['/api/v3/workflows', '/api/v3/workflows/9/generate-plan']);
  await client.approvePlan(9);
  await client.approveExecution(9);
  await client.execute(9);
  assert.deepEqual(calls.slice(2).map(c => c.url), ['/api/v3/workflows/9/approve-plan', '/api/v3/workflows/9/approve-execution', '/api/v3/workflows/9/execute']);
  assert.deepEqual(JSON.parse(calls[2].init.body), {});
  assert.deepEqual(JSON.parse(calls[3].init.body), {});
  assert.ok(calls.every(c => c.init.method === 'POST'));
});

test('plan revision and task cancellation use their dedicated endpoints', async () => {
  const calls = [];
  const client = createWorkflowClient(async (url, init) => { calls.push({ url, init }); return {}; });
  await client.revisePlan(12, { plan: { goal: 'Revised' } });
  await client.cancel(12);
  assert.equal(calls[0].url, '/api/v3/workflows/12/revise-plan');
  assert.equal(JSON.parse(calls[0].init.body).plan.goal, 'Revised');
  assert.equal(calls[1].url, '/api/v3/workflows/12/cancel');
});

test('reviewed changes require a separate apply call bound to the review hash', async () => {
  const calls = [];
  const client = createWorkflowClient(async (url, init) => { calls.push({ url, init }); return {}; });
  await client.apply(7, 'a'.repeat(64));
  assert.equal(calls[0].url, '/api/v3/workflows/7/apply');
  assert.deepEqual(JSON.parse(calls[0].init.body), { review_hash: 'a'.repeat(64), reviewed: true });
});

test('provider routing options are explicit and separate from plan and execution approvals', async () => {
  const calls = [];
  const client = createWorkflowClient(async (url, init) => { calls.push({url, init}); return {}; });
  await client.generatePlan(3, {provider:'codex_cli',consent_to_provider:true,fallback_provider:'gemini',consent_to_fallback:true});
  assert.deepEqual(JSON.parse(calls[0].init.body), {provider:'codex_cli',consent_to_provider:true,fallback_provider:'gemini',consent_to_fallback:true});
  assert.equal(calls.length,1);
  assert.match(calls[0].url,/generate-plan$/);
});

test('hosted workflow history is scoped by project and read through the API', async () => {
  const calls = [];
  const client = createWorkflowClient(async (url, init) => { calls.push({url, init}); return {}; });
  await client.list('a'.repeat(32));
  await client.get(4);
  assert.deepEqual(calls.map(c => c.url), [
    `/api/v3/workflows?cloud_project_id=${'a'.repeat(32)}`,
    '/api/v3/workflows/4',
  ]);
  assert.ok(calls.every(c => c.init.method === 'GET'));
});
