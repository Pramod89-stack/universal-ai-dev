# V3 Phase 4: Git review and publishing

Git review is bound to the active registered repository root. Read-only status reports branch, origin, GitHub CLI authentication, changed paths and diffs. Untracked text contents appear in the diff panel; binary files are identified. Diff responses redact lines matching likely secret patterns.

Staging is explicit and selective. The backend refuses paths with existing staged user changes, scans selected content and the index, and stages only selected paths. A dashboard session records which paths it staged. Commit previews require those session-staged paths to remain unchanged. Commits use a temporary index initialized from HEAD, then add only approved paths; other staged entries remain untouched and are never part of the commit.

Before preview approval, required checks run: backend unittest discovery, Python syntax compilation, frontend tests, and the production build. A commit approval is bound to branch, HEAD, selected paths, message, and diff; it expires after ten minutes and is consumed once. Push has a different ten-minute, one-use approval, verifies GitHub CLI authentication, checks remote history for divergence, and pushes only `HEAD` to the current `v3-dev` branch. There is no force-push path. Deployment is separate.

The secret scanner recognizes common private key headers, GitHub/AWS/cloud tokens, bearer tokens, credential assignments and database URLs. Values are not returned in findings. Safe placeholder strings are ignored. Detection is heuristic: false positives and missed formats are possible. A user should inspect the complete preview before approving.

Authentication setup: install the official GitHub CLI and run `gh auth login` in Termux. Do not paste credentials into the dashboard. If `gh auth status` fails, publishing is blocked.
