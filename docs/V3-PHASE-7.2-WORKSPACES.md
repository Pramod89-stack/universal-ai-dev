# V3 Phase 7.2 — private cloud workspace status

## Implemented in this milestone

- Private owner sign-in remains offline-provisioned; public registration is not available.
- A new additive schema migration stores owner-scoped cloud project metadata separately from legacy Termux folder registrations.
- Hosted projects can be created, listed, opened, searched in the UI, renamed, archived, explicitly deleted, imported, and exported. Data lives beneath `UNIVERSAL_AI_DATA/owner-projects/<owner-id>/<opaque-project-id>` and survives application restarts.
- File endpoints enforce owner checks in the service layer, reject traversal, `.git`, and symlink paths, bound file counts and text sizes, and use atomic replacement plus an expected SHA-256 to reject stale edits.
- The responsive owner workspace has project search and file editing on desktop and mobile layouts. Explicit delete asks for confirmation.
- Hosted API access is authenticated and cookie writes keep the existing origin and CSRF checks. Legacy Termux routes and project storage remain unchanged.
- Offline backup, restore, SQLite integrity, and cloud-file digest verification are available through `scripts/workspace_backup.py`.

## Still blocked or disabled

- Hosted workflow, task, approval, execution-history, Git, and deployment routes remain closed. Existing workflow/task/approval data is not owner-scoped; the cloud project IDs are intentionally separate from local project IDs. Do not expose those APIs until additive ownership and service-level checks cover every related resource.
- Hosted code execution is disabled. The current Codex runner executes on the API host and is only suitable for the local Termux setup.
- Import/export currently uses a JSON archive containing UTF-8 text files only (1 MB per file, 20 MB import). Binary assets and zip archives are not supported.
- Filesystem metadata and file bytes are persisted together across restart, but SQLite and filesystem writes are not a single transaction. A process or disk failure between file replacement and metadata update can require restoring the latest backup.
- Same-file concurrent saves are detected by expected digest and a second pre-replacement check. Cross-device synchronization has not been tested and is not claimed here. The SQLite deployment remains single-instance; no distributed locking is provided.
- Symlink checks reject existing links and parent links. The filesystem assumes the application-owned storage root is not writable by another operating-system user; this is not a defense against a hostile local administrator or concurrent filesystem tampering.
- No public deployment is enabled by this milestone. Configure HTTPS, private network access, durable storage, and an offline owner before any deployment.

## Backup and restore

Stop writes before taking a filesystem-level copy, and keep backups outside the application data directory. Create and verify a backup:

```sh
python scripts/workspace_backup.py backup /secure/backups/uad-$(date -u +%Y%m%dT%H%M%SZ)
python scripts/workspace_backup.py verify /secure/backups/uad-YYYYMMDDTHHMMSSZ
```

The SQLite database is copied using SQLite's online backup API; the project directory is copied with symlink preservation so verification can reject unexpected links and check every tracked file digest. Keep multiple dated backups on separate storage. To restore, stop the service and move the current database and `owner-projects` directory to a separately named recovery location; restore refuses to overwrite either. Then run `python scripts/workspace_backup.py restore /secure/backups/<backup> --confirm-empty-target` and verify the restored data before starting the service. Never remove the recovery copy until the workspace has been checked.

Verification checks SQLite `PRAGMA integrity_check`, every registered project directory, and every file digest recorded by the application. It does not verify provider credentials or local Termux project folders.

## Phase 8 follow-up

The historical Phase 7.2 limitation about hosted workflow ownership has since been addressed for cloud project planning and workflow approval history. See [Phase 8 workspace status](V3-PHASE-8-WORKSPACE.md). Hosted execution, terminal access, cloud diff application, Git, and deployment remain closed because no isolated hosted worker is installed or verified.
