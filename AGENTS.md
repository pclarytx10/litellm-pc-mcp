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
5. Tokens: `read` for agents that only look, `control` only where changes are intended, and only after the transport question below is settled.
6. **[ASK]** Before the first control token: the service speaks plain HTTP. Either the human confirms the network is trusted (for example Tailscale, with `listen_host` set to the Tailscale address and clients using it), or TLS goes in front.
7. **[ASK]** Before the first change on a production proxy: run the scratch-proxy tests (`tests/scratch.py`), configure a `test_key_file` (without it a change is only "not confirmed"; the key's model list needs each group and every deployment id, see the README), and set `group_aliases` to match existing deployment ids.

## Changing the pool

1. Read `get_pool`, then call the tool with `dry_run: true`. Show the human the `actions`, `group_after`, `session_affinity` and `post_swap_checklist`.
2. **[ASK]** before the real call. A single-deployment group means a client-visible outage.
3. **[NEVER]** pass `confirm_outage: true` unless the human agreed to that outage.
4. A swap: `add_deployment` (weight 0) → `drain` the old one (after raising the new one with `set_weight`) → wait for in-flight requests (the tool cannot see them) → `remove_deployment`. A host switching model in place has the same id: `remove_deployment` first, then `add_deployment`.
5. Read the result. `ok: false` with `rollback.status` `done` or `nothing to undo`: report and stop. `stopped` or `failed`: **do not retry**; show the human the differences and the backup name.
6. `verification.status: "not confirmed"` is not success: no pinned chat was sent. Report it.
7. Work through `post_swap_checklist` with the human.

## Verify

- `GET /health` returns `{"ok": true}` with no other detail.
- `get_pool` matches the proxy's `/model/info`; no key appears anywhere in any tool output.
- `check_pool` reports every active deployment healthy; a drained one is skipped for chat unless `chat: all`.
- A bad or missing token gets 401 and an `auth_failed` line in `get_audit_log`.
