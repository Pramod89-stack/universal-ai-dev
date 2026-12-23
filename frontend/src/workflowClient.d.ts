export function createWorkflowClient(request: (url: string, init?: RequestInit) => Promise<any>): {
  list(cloudProjectId?: string): Promise<any>;
  get(id: number): Promise<any>;
  create(body: any): Promise<any>;
  generatePlan(id: number, body: any): Promise<any>;
  revisePlan(id: number, body: any): Promise<any>;
  approvePlan(id: number): Promise<any>;
  approveExecution(id: number): Promise<any>;
  execute(id: number): Promise<any>;
  cancel(id: number): Promise<any>;
  apply(id: number, review_hash: string): Promise<any>;
};
