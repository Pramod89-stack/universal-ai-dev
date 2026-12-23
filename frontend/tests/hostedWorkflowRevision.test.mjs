import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

// The frontend test setup has no JSX/DOM renderer, so guard the actual App
// call sites directly instead of re-testing only the transport helper.
const appPath = join(dirname(fileURLToPath(import.meta.url)), '..', 'src', 'App.tsx');

test('hosted and local plan revisions send the backend plan wrapper', async () => {
  const source = await readFile(appPath, 'utf8');
  const compact = source.replace(/\s+/g, '');
  const hostedStart = compact.indexOf('functionHostedWorkflow(');
  assert.notEqual(hostedStart, -1, 'HostedWorkflow component is missing');
  const hosted = compact.slice(hostedStart);

  assert.ok(hosted.includes('constplan=JSON.parse(planText);voidaction(()=>workflowApi.revisePlan(current.id,{plan}))'));
  assert.ok(!hosted.includes('workflowApi.revisePlan(current.id,{plan:JSON.parse(planText)})'));
  assert.ok(!hosted.includes('workflowApi.revisePlan(current.id,JSON.parse(planText))'));
  assert.ok(compact.includes("workflowAction('revise-plan',{plan:JSON.parse(planText)})"));
});

test('hosted workflow actions and history stay on the shared client and selected project', async () => {
  const source = await readFile(appPath, 'utf8');
  const compact = source.replace(/\s+/g, '');
  const hostedStart = compact.indexOf('functionHostedWorkflow(');
  const hosted = compact.slice(hostedStart);

  assert.ok(hosted.includes('constworkflowApi=useMemo(()=>createWorkflowClient(api),[])'));
  assert.ok(hosted.includes('constr=awaitworkflowApi.list(project.id)'));
  assert.ok(hosted.includes('constr=awaitworkflowApi.create({request:requestText,cloud_project_id:project.id})'));
  assert.ok(hosted.includes('voidaction(()=>workflowApi.generatePlan(current.id,{provider,model,consent_to_provider:true}))'));
  assert.ok(hosted.includes('Loadingworkflowhistory'));
  assert.ok(compact.includes('<HostedWorkflowkey={selected.id}project={selected}/>'));
  assert.ok(compact.includes('constr=awaitworkflowApi.apply(workflow.id,workflow.review_hash);'));
});

test('hosted workflow cancellation also covers a running workflow', async () => {
  const source = await readFile(appPath, 'utf8');
  const compact = source.replace(/\s+/g, '');
  const hostedStart = compact.indexOf('functionHostedWorkflow(');
  const hosted = compact.slice(hostedStart);

  assert.ok(hosted.includes("['draft','planned','plan_approved','execution_approved','running'].includes(current.status)"));
  assert.ok(hosted.includes('workflowApi.cancel(current.id)'));
});
