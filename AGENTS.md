# Agent instructions: installing and operating litellm-pc-mcp

Read this before touching a machine. It is a procedure with stops, not a script to run top to bottom. [README.md](README.md) says what the project is; this file says how an agent installs and verifies it, and where it must hand back to a human.

## Ground rules

1. **Plan, then ask before each privileged or production-affecting step.** Run only read-only commands until the human agrees. Restarting the LiteLLM proxy interrupts in-flight requests (about 25 seconds): always ask first.
2. **[NEVER] print, log, commit or paste credentials:** the proxy admin key, the test key, any engine key, or an MCP token. If one appears in output you can see, say so and recommend rotating it. Create tokens only on request, and put them straight into the client without displaying them (see the README for a one-liner pattern).
3. **[NEVER] weaken the credential rules:** no key file readable by group or others, no admin key in a client's environment, no admin key as the test key.
4. **[NEVER] add a free-form tool** (a shell, a raw proxy passthrough, an arbitrary `api_base`, custom args). Deployments may only point at hosts in the registry; groups must be in the allow-list. New settings go in with a type and limits.
5. **[NEVER] change the proxy's pool except through this tool or the proxy's API** once `store_model_in_db` is on. Editing `config.yaml`'s model list no longer changes the pool.
6. **Check for concurrent changes.** Other people and tools edit the proxy. Before a change, compare current state with what you last saw; if it differs, stop and report.
7. Do not commit or print `config.json`, key files, `tokens.json`, `audit.jsonl`, backups, or real host names and addresses.

## Install (read-only first)

1. Interview, change nothing: Python 3.9+ present, where the proxy runs, `store_model_in_db` set, deployments stored in the database (`db_model: true` in `/model/info`), the user that will run the service, a free port (default 8091).
2. **[ASK]** Create the state directory (`~/litellm-pc-mcp`, mode 700), `config.json` from `config.example.json` with the real registry and groups, and the key file(s) (mode 600). The human supplies or approves where the admin key comes from.
3. `python3 -m litellm_pc_mcp --check-config`. Fix what it reports.
4. **[ASK]** Run in the foreground first, call `check_pool` and `get_pool`, then install a service unit.
5. Tokens: `read` for agents that only look, `control` only where changes are intended (control tools arrive in a later version).

## Verify

- `GET /health` returns `{"ok": true}` with no other detail.
- `get_pool` matches the proxy's `/model/info`; no key appears anywhere in any tool output.
- `check_pool` reports every active deployment healthy; a drained one is skipped for chat unless `chat: all`.
- A bad or missing token gets 401 and an `auth_failed` line in `get_audit_log`.
