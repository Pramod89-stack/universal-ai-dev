/** Frontend transport for the explicit V3 workflow actions. */
export function createWorkflowClient(request) {
  const post = (url, body = {}) => request(url, { method: 'POST', body: JSON.stringify(body) });
  const get = url => request(url, { method: 'GET' });
  return {
    list: cloudProjectId => get('/api/v3/workflows' + (cloudProjectId ? `?cloud_project_id=${encodeURIComponent(cloudProjectId)}` : '')),
    get: id => get(`/api/v3/workflows/${id}`),
    create: body => post('/api/v3/workflows', body),
    generatePlan: (id, body) => post(`/api/v3/workflows/${id}/generate-plan`, body),
    revisePlan: (id, body) => post(`/api/v3/workflows/${id}/revise-plan`, body),
    approvePlan: id => post(`/api/v3/workflows/${id}/approve-plan`),
    approveExecution: id => post(`/api/v3/workflows/${id}/approve-execution`),
    execute: id => post(`/api/v3/workflows/${id}/execute`),
    cancel: id => post(`/api/v3/workflows/${id}/cancel`),
    apply: (id, review_hash) => post(`/api/v3/workflows/${id}/apply`, { review_hash, reviewed: true }),
  };
}
