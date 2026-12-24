# Universal AI Dev — Version 3 Architecture

## Core principles
- Preserve existing local data and registered project folders.
- Develop Version 3 only on v3-dev.
- Prefer free and documented integrations.
- Never assume API access is free.
- Keep credentials on the backend.
- Never automate private website endpoints.

## AI providers
- Modular provider interface.
- Codex CLI compatibility.
- Investigate documented OpenAI sign-in and Codex interfaces.
- Separate Gemini adapter.
- Optional local model provider.
- Report model, quota, cost, and data-use limitations.

## Workflow
1. Draft user request.
2. Generate structured plan.
3. User approves or revises plan.
4. User separately approves code execution.
5. Review output and Git diff.
6. User separately approves GitHub push.
7. User separately approves deployment.

All approval rules must be enforced by the backend.

## Implementation phases
1. Database migrations and workflow state model.
2. AI provider architecture.
3. Planning and approval APIs.
4. Controlled Codex execution.
5. GitHub push and Vercel deployment gates.
6. Project context and screenshots.
7. Voice input.
8. Native Android companion.

## Security
- Preserve loopback binding.
- Do not expose unauthenticated APIs to LAN.
- Exclude secrets and environment files from AI context.
- Limit file sizes and output.
- Preserve existing uncommitted changes.
- Back up SQLite before migrations.
- Never automatically reset or clean Git.
- Require explicit consent before remote data transfer.

## Testing
- Local workflow regression tests.
- Database migration tests.
- Provider contract tests.
- Approval state-machine tests.
- Execution security tests.
- Git and deployment approval tests.
- Context and upload validation tests.

## Rollback
- Keep the stable release on main.
- Keep Version 3 on v3-dev.
- Use additive database migrations.
- Preserve task history and project files.
- Disable new integrations through configuration.

## Planning provider implementation notes
- Planning providers are backend-only and disabled until explicitly enabled in configuration. Codex is reported available only when installed and authenticated; configured Gemini credentials are not treated as a verified API connection.
- Codex CLI planning uses its documented non-interactive exec interface in read-only mode from an empty temporary directory. After explicit provider consent, the backend may include a bounded, secret-filtered local project context sample in the request; Codex is not given the registered project as its working directory.
- Gemini uses the documented generateContent REST API and a backend-only API key. Key presence is never returned by status APIs.
- Generated plans follow a validated JSON schema and are stored through the Phase 1 workflow state transition. Provider requests require explicit consent in the planning request.
- ChatGPT-plan token sharing is not implemented. Licensing, eligibility, consent details, and preview availability remain open requirements.


## Phase 7.2 status — private cloud workspace foundation

Phase 7.2 remains **incomplete**. The separate owner-scoped text project API and responsive project UI are implemented. Legacy local project, workflow, task, planning, execution, Git, and Vercel routes remain unavailable in production because those records and host integrations have no owner scope. Public registration is disabled; the owner is provisioned offline. Local Termux behavior remains available without authentication. See [V3 Phase 7.2 workspace status](V3-PHASE-7.2-WORKSPACES.md) for implemented behavior, backup steps, and remaining blockers.

## Private cloud workspace milestone

The hosted owner-only text project store is implemented separately from local `projects`, `tasks`, and `workflows`. Its owner-scoped project IDs cannot be passed into legacy execution. Owner sessions gate `/api/workspace/projects`; no public registration exists. Project storage uses persistent filesystem bytes plus SQLite metadata and file digests. Stale text writes are rejected. The backend has no multi-instance coordination; cross-device synchronization is therefore not asserted as verified. Hosted workflow history and execution remain blocked until all workflow, task, approval, and review records can be scoped in their service functions. See [V3 Phase 7.2 workspace status](V3-PHASE-7.2-WORKSPACES.md).
