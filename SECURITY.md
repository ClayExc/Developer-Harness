# Security Policy

## Security Model & Boundaries

Developer Harness runs **locally** and is designed to be non-intrusive:
- It verifies code in isolated temporary source snapshots before accepting changes and never auto-runs `git commit`, `git push`, or remote deployments.
- It strips `DEEPSEEK_API_KEY` and `HARNESS_WEBHOOK_URL` from test/build subprocess environments and never forwards raw logs, source code, or environment variables in webhook payloads.
- It enforces static secret/credential path blocking (`guard.py`) and read-only path protection (`readonly_files`) on patches and diffs.
- Commands configured in task files still execute with the local user's OS privileges; **only run trusted repositories, task configs, and patches**, and never place secrets or private credentials in task JSON files.

## Reporting a Vulnerability

Please **do not** disclose security vulnerabilities in public issues.

Report vulnerabilities privately through GitHub's official Security Advisory channel:
- https://github.com/ClayExc/Developer-Harness/security/advisories/new

Include reproduction steps, affected version (`harness --version`), and impact scope. Confirmed issues will be acknowledged and fixed with regression tests before disclosure.
