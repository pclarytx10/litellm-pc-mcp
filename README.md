# litellm-pc-mcp

A small, server-side MCP tool that lets an agent look at, and (in later versions) change, which engines and models are in a [LiteLLM](https://github.com/BerriAI/litellm) proxy's pools, safely. It is the fleet and pool layer that [inference-control](https://github.com/pclarytx10/inference-control) lists as planned: inference-control controls one inference box; this tool controls how the LiteLLM proxy routes to those boxes.

Status: **version 0.1, read-only.** Control tools (add, remove, re-weight, drain, restore, rollback) come next; see [docs/litellm-pc-mcp-project-plan.md](docs/litellm-pc-mcp-project-plan.md).

## Why not use LiteLLM's API directly, or a general LiteLLM MCP?

- **The admin credential stays on the server.** LiteLLM's model API needs a proxy-admin key, which also controls keys, teams and spend. The agent gets only a revocable `read` or `control` token.
- **Small, typed surface.** A handful of tools, not the whole admin API.
- **Safety is enforced by the server, not by the agent's discipline.** Deployments may only point at hosts in a registry; groups are allow-listed; every control call is audited. Later versions add the engine check before adding, a refusal to empty a pool, scoped backup and rollback.
- **Monitoring is not part of this.** [hermes-stats-dash](https://github.com/pclarytx10/hermes-stats-dash) already shows live health, cooldowns and routing history. This tool reports *configured* pool state and verifies it.

## Requirements

- Python 3.9 or newer, standard library only. Runs as a normal user, next to the proxy.
- LiteLLM with `store_model_in_db: true` and its deployments stored in the database. Models defined in `config.yaml` can be listed but never changed through the proxy's API. Tested on LiteLLM 1.113.1. See the plan for the migration and for the API behaviors this relies on.

## Tools (read-only version)

| Tool | What it does |
|---|---|
| `get_pool` | Every group and deployment: id, host, weight and configured share, concurrency, timeouts, the capability flags that are on, database or YAML source, warnings, and a routing/retry/affinity summary |
| `get_deployment` | One deployment in full, with its group peers |
| `list_hosts` | The host registry, who uses each host, deployments whose `api_base` is not registered, and the managed groups |
| `check_pool` | Verify, changing nothing: each engine is asked directly whether it serves the declared model; with a test key, one tiny chat pinned to each deployment (`model` = its `model_info.id`) must come back from that deployment |
| `get_audit_log` | Recent audited calls (control calls and rejected logins) |

No tool ever returns a key. Output is built from a whitelist of fields, and the audit log redacts credential-shaped values.

## Setup

```bash
cp config.example.json ~/litellm-pc-mcp/config.json     # edit: proxy URL, groups, host registry
install -m 600 /dev/null ~/litellm-pc-mcp/admin.key      # put the proxy admin key in it (see below)
python3 -m litellm_pc_mcp --check-config                 # validates the config and key file permissions
python3 -m litellm_pc_mcp --make-token claude --scope read
python3 -m litellm_pc_mcp                                # listens on 127.0.0.1:8091
```

- **Admin key.** `admin_key_file` holds one proxy-admin credential, readable only by the service user (the tool refuses a file that group or others can read). A dedicated admin virtual key is preferable to the master key if your LiteLLM allows one with the needed model routes; this has not been verified.
- **Test key.** `test_key_file` is optional: a virtual key allowed to call the managed groups, used only for the pinned chat in `check_pool`. Without it, `check_pool` still checks every engine and says chat checks were skipped. Never use the admin key here.
- **Host registry.** `hosts` lists the only `api_base` values deployments may use. Optional per-host `api_key_file` is for engines that check a key; it is never returned.
- **Port.** 8091 is the default so it does not collide with the proxy (8080), a telemetry collector (8082) or inference-control's status page (8090).

Add the server to a client:

```bash
claude mcp add --transport http litellm-pools http://<host>:8091/mcp --header "Authorization: Bearer <token>"
```

Tokens are shown once and stored as a hash in `tokens.json` (mode 600). `--list-tokens`, `--revoke-token NAME`. A token's scope cannot be changed: revoke and make a new one. Claude Code keeps the token in plain text in `~/.claude.json`, and over plain `http` it crosses the network unencrypted, so use a trusted network or put TLS in front. Ten failed token attempts from one address lock it out for five minutes.

## Files

| File | Purpose |
|---|---|
| `litellm_pc_mcp/config.py` | Config parsing and validation, key-file rules |
| `litellm_pc_mcp/litellm_api.py` | Clients for the proxy and for an engine's `/models` |
| `litellm_pc_mcp/pool.py` | `get_pool`, `get_deployment`, `list_hosts`, `check_pool` |
| `litellm_pc_mcp/mcp.py` | Tool registry, argument validation, scope checks, JSON-RPC |
| `litellm_pc_mcp/tokens.py`, `audit.py` | Scoped tokens, JSON-lines audit log with redaction |
| `litellm_pc_mcp/server.py` | HTTP front end (`POST /mcp`, `GET /health`) and token commands |
| `tests/` | Unit tests against a fake proxy and fake engines: `python3 -m unittest discover -s tests -t .` |

## Security notes

- The tool can read your whole pool configuration, including internal addresses. Treat tokens as credentials.
- `config.json`, key files, `tokens.json`, `audit.jsonl` and backups are runtime state and are in `.gitignore`. Keep real host names and addresses out of the repository; use placeholders in examples.
- No free-form input reaches the proxy: arguments are typed and strictly validated, and deployments can only point at registered hosts.

## Licence

MIT, see [LICENSE](LICENSE).
