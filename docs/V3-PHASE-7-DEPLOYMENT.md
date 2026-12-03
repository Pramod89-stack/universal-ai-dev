# V3 Phase 7 — authentication foundation and hosted security boundary

## What this phase implements

Production mode provides private-owner login, `GET /api/auth/me`, and logout. Passwords are stored as salted PBKDF2-HMAC-SHA256 hashes (600,000 rounds), never plaintext. A version 7 SQLite migration adds users, opaque server-side sessions, CSRF tokens, and authentication attempt records. Session cookies are HttpOnly, Secure in production, SameSite=Lax, host-only, and expire after 12 hours. Logout revokes the server-side session. Login uses a per-source-address limit of 12 attempts per 15 minutes. Login failures use a generic message. Unsafe browser requests must have an allowlisted Origin; authenticated writes also need the session CSRF token in `X-CSRF-Token`. Auth responses are marked no-store.

The frontend has an owner sign-in screen and sign-out. Public registration is disabled. It stores no bearer token or provider key in JavaScript; the browser sends the HttpOnly cookie and keeps only the CSRF value in page memory. Local Termux mode keeps the existing unauthenticated local workflow.

## Hosted features are intentionally closed

The rest of the application is still a single-operator local workspace. Project paths point to server folders, and project/task/workflow/deployment rows do not have user ownership. Codex, shell, filesystem, Git, and Vercel integrations run with host resources and credentials. Production therefore returns HTTP 503 for all current workspace routes, including project, task, planning, workflow, system, Codex, Git/GitHub, and Vercel APIs. Only health/readiness and account authentication routes remain available. This boundary also blocks ID-guessing attacks by preventing access to the shared records. It does **not** implement per-user project/workflow data or authorize those features; do not describe this as a usable multi-user workspace.

Owner accounts are created once from a private operator shell using `PYTHONPATH=backend python -m app.provision_owner`; the command prompts without echoing the password and refuses if any account already exists. There is no password recovery or account deletion flow. If an older database contains multiple accounts, login fails closed and the owner must resolve it offline before provisioning or login. The IP-based limiter is a basic safeguard, not a substitute for edge rate limiting; it trusts only the direct connection address and is not coordinated across multiple backend instances. Sessions are not refreshed, and users must sign in again after 12 hours. Password reset and session management beyond logout are not implemented.

## Architecture decisions still required

Before enabling hosted workspace features, choose and implement:

1. A tenant data model and authorization layer covering projects, tasks, workflows, approvals, audit records, and deployments. Every query and mutation must include the authenticated owner/tenant, with migration rules for pre-existing local records.
2. A supported production database and multi-instance migration/concurrency approach. Current SQLite is single-instance and local-first.
3. An isolated execution service for code work. Never mount a shared host workspace or expose host shell, Git, Codex CLI, or Vercel credentials to public users. Define per-user ephemeral workers, least-privilege credentials, network/filesystem limits, cleanup, and audit attribution before reopening these APIs.
4. Account verification/recovery and operational protections such as edge rate limits, request-size limits, security monitoring, backup/restore, and dependency/image review.

The cookie design assumes the frontend and API are same-site over HTTPS (for example, sibling subdomains under one registered domain). `SameSite=Lax` is not intended for unrelated cross-site frontend and API domains. If unrelated sites are required, choose a reviewed BFF or a carefully threat-modeled `SameSite=None; Secure` deployment with strict origin controls. Terminate TLS at a trusted proxy, set HSTS there, and configure only the exact frontend origin. Do not trust forwarded IP headers until trusted-proxy handling is explicitly configured.

## Configuration and operation

- `UAD_ENV=production` enables the hosted account boundary; default `development` preserves Termux behavior.
- `UAD_HOST` must be non-loopback for the container and `UAD_CORS_ORIGINS` must contain exact HTTPS origins. Wildcards and HTTP origins are rejected.
- `VITE_API_BASE_URL` is a public API origin, never a place for credentials.
- Provider API keys and CLI credentials remain backend-only. In current production mode, provider planning endpoints are closed along with all workspace APIs.
- `UNIVERSAL_AI_DEV_DATA` / `UNIVERSAL_AI_DEV_DB` select SQLite storage. Keep it on durable, access-restricted storage and operate only one backend instance.
- Versioned SQLite migrations are transactional and create a pre-migration database copy. This copy is not a backup plan; arrange encrypted backups and restore checks separately.

Do not externally deploy this code as a multi-user workspace. No deployment, account creation, external upload, or paid service was used for this work.

## Endpoint audit result

The API inventory is: `/api/health`, `/api/ready`; account routes under `/api/auth`; projects under `/api/projects`; task history under `/api/tasks`; local machine status under `/api/system`; Codex CLI status and tasks under `/api/codex`; providers and workflow planning/state/execution under `/api/v3`; Git/GitHub operations under `/api/github`; and Vercel operations/history under `/api/vercel`. Before this phase, production used one shared bearer secret, while local development routes had no user identity or object ownership checks. An authenticated user could not be safely added to that model because IDs and server-side project paths were global. In production now, only health/readiness and `/api/auth/{config,login,me,logout}` are reachable. All other API route groups are denied before their handlers run. Development intentionally remains a trusted local single-user service.


## V3 Phase 7.3 + 7.4: private owner access and device access readiness

Public account creation has been removed. Create the sole owner account directly on the backend host after setting `UNIVERSAL_AI_DEV_DATA` / `UNIVERSAL_AI_DEV_DB` to the intended durable data location:

```sh
cd backend
UAD_ENV=production PYTHONPATH=. python -m app.provision_owner
```

The username and password are prompted interactively; password input is hidden. Provisioning refuses to create an account if the database already contains any users. It never prints or stores the submitted password. Existing databases with multiple users fail closed at login and need offline recovery by the owner. Login remains rate limited to 12 attempts per source address in 15 minutes. The session is server-side, opaque, HttpOnly, Secure in production, SameSite=Lax, expires after 12 hours, and is revoked on logout. Unsafe auth requests require the exact configured Origin and CSRF token. The database stores session-token hashes; the browser receives only the CSRF value in memory.

The hosted backend has a separate owner-scoped text project API at `/api/workspace/projects`, backed by SQLite metadata and files in the configured data directory. The API requires the offline-provisioned owner session. Legacy project/task/workflow/planning/execution/Git/Vercel routes remain unavailable in production because those records are not owner scoped and the runner executes on the API host. Local Termux routes and execution are unchanged. Local Codex temporary-copy review is not container isolation and is not a cloud execution claim.

### Private deployment shape and requirements

Use one private backend instance and a durable, access-restricted volume; terminate TLS at a maintained HTTPS reverse proxy or private gateway, with HSTS, strict request size limits, network firewall rules, and an owner-only access layer such as a private VPN or identity-aware gateway. Keep the API inaccessible from the public internet where practical. Set only the exact HTTPS frontend origin in `UAD_CORS_ORIGINS`; CORS is an additional browser control, not authentication. Keep `UAD_ENV=production`, store DB/data backups encrypted and separately, and keep provider or host credentials out of frontend build variables. Do not trust forwarded client addresses unless the proxy trust chain is explicitly configured.

Android and Windows can use the same responsive browser frontend after a private HTTPS deployment is available. The frontend is browser based; neither device should run the hosted backend. Separate owner sessions can sign in from Android and Windows browsers, but cross-device behavior has not been tested; the single-instance service and expected-digest write conflicts do not provide multi-instance synchronization. Resource sizing, cloud database choice, storage lifecycle, deployment network policy, backups/restore drills, and independent security review are deployment requirements still to be selected. No hosting provider, resources, or credentials are selected here.

### Phase 7.3/7.4 blockers

- No hosted workflow/task/approval ownership and service scoping.
- No multi-instance database or filesystem locking, so deploy only one backend instance. Cross-device UI behavior has not been tested.
- Backup and restore procedures now exist with SQLite and file digest checks, but operational backup rotation and recovery drills remain the operator’s responsibility.
- No separate isolated execution worker/container, enforceable resource/network limits, or tested cancellation/recovery; hosted execution stays disabled.
- Frontend currently shows an unavailable state after owner login; full Android/Windows workspace flows and synchronization are not complete. Existing CSS has responsive navigation, but that does not complete these cross-device requirements.
- HTTPS termination, private network access, firewall policy, durable storage, encrypted backups, monitoring, and recovery operations must be configured and tested by the eventual deployment operator.

## Phase 8 update

Hosted workflow and provider planning routes are now available to the authenticated owner and are scoped to the owner's cloud project. Legacy workflow/task rows stay unowned and are excluded from hosted queries. Hosted execution, terminal, apply, Git, and deployment remain disabled; see [Phase 8 workspace status](V3-PHASE-8-WORKSPACE.md) for the migration, worker contract, exact infrastructure requirements, and verification limits.
