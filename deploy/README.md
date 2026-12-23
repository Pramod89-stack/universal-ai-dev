# Deployment templates

These files are reviewed templates, not applied infrastructure. No cluster,
database, bucket, role, secret, or cloud resource is created by this repository.
Fill in environment-specific values with an operator-controlled process and keep
all credentials outside Git.

## Contents

- `postgres/least-privilege.sql` — dedicated application login role with no
  cluster-level privileges. Passwords are set out-of-band.
- `sandbox/namespace.yaml` — restricted Pod Security Admission namespace.
- `sandbox/runtimeclass-gvisor.yaml` — gVisor RuntimeClass template.
- `sandbox/network-policy-default-deny.yaml` — namespace-wide default-deny
  ingress and egress.

## Preconditions

1. PostgreSQL 15+ with TLS verification and a dedicated database.
2. Private S3-compatible project and artifact buckets over HTTPS.
3. A real gVisor, Kata, or Firecracker runtime and a dedicated sandbox node pool.
4. A fixed executor image pinned by sha256 digest.
5. A secret manager for `DATABASE_URL`, `UAD_TRANSFER_SECRET`, S3 credentials, and
   per-worker credentials.
6. The staging drill and every operator verification gate completed.

## Order of operations

1. Apply `postgres/least-privilege.sql` as a cluster administrator, then set the
   role password through the secret manager.
2. Start the API once with hosted execution still disabled so additive schema
   initialization runs, then run
   `PYTHONPATH=backend python scripts/verify_migrations.py --database postgresql`
   (read-only; it never creates or migrates the database) and expect schema
   version 13. Stop the instance if you are only preparing the schema.
3. Install the strong runtime, then apply the namespace and RuntimeClass.
4. Apply the default-deny NetworkPolicy.
5. Deploy the API with hosted execution still disabled and verify `/api/ready`.
6. Run the canary snapshot/result/review/apply/rollback drill.
7. Only then attest the `UAD_VERIFY_*` flags and enable execution.

## Explicit non-goals

- No local subprocess or Docker-only executor.
- No public bucket or presigned artifact URL.
- No shared worker token in production.
- No claim that PostgreSQL, object storage, or sandbox isolation is verified
  until the real-component drills pass.

See `docs/V3-PHASE-12-OPERATIONS.md` for the full runbook.
