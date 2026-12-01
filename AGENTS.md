# Repository Instructions

This is a **public** repository (`johanesalxd/random-stuff`, `main`). Every tracked file and commit must remain strictly public, portable, and free of credentials, internal corporate references, private identifiers, `uv.lock`, `agent-config.json`, `temp/`, `scratch/`, and `*.tmp`.

## Commands & Verification

```bash
# Run full public-hygiene check (repo tree + staged changes)
/usr/bin/python3 -IB evals/check_public_hygiene.py

# Enable repository-tracked git hooks once per clone
git config core.hooksPath hooks

# Run Python demos with isolated project environments (never commit uv.lock)
uv run <script.py>
```

## Workspace Layout

| Path | Purpose |
| --- | --- |
| `agent_stuff/` | Portable global `AGENTS.md` and `CODE_STANDARDS.md` baseline |
| `<demo_name>/` | Self-contained GCP/BigQuery demos — read local `README.md` or nested `AGENTS.md` before editing |
| `evals/check_public_hygiene.py` | Stdlib-only public hygiene, secret, and denylist scanner |
| `hooks/pre-push` | Pre-push gate running `check_public_hygiene.py --require-denylist` |

## Hygiene Rules

- Never commit `.env` (provide `.env.example` placeholders only), `*.pem`, `*.key`, `uv.lock`, `agent-config.json`, or `*.tmp`.
- Use obvious placeholder IDs (`example-project-id`, `your-bucket-name`) instead of personal or private identifiers.
- Keep `GEMINI.md` and `CLAUDE.md` as symlinks to `AGENTS.md`.
