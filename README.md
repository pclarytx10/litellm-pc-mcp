# litellm-pc-mcp

A small, server-side MCP tool that lets an agent look at and change which engines and models are in a [LiteLLM](https://github.com/BerriAI/litellm) proxy's pools, safely. It is the fleet and pool layer that [inference-control](https://github.com/pclarytx10/inference-control) lists as planned: inference-control controls one inference box; this tool controls how the LiteLLM proxy routes to those boxes.

Status: **version 0.2.** Read and control tools are built, unit-tested against a fake proxy, and passed the integration and concurrency scenarios on a scratch LiteLLM 1.113.1 (see Testing). No control call has yet been made on a production proxy. See [docs/litellm-pc-mcp-project-plan.md](docs/litellm-pc-mcp-project-plan.md).

## Why not use LiteLLM's API directly, or a general LiteLLM MCP?

- **The admin credential stays on the server.** LiteLLM's model API needs a proxy-admin key, which also controls keys, teams and spend. The agent gets only a revocable `read` or `control` token.
- **Small, typed surface.** A handful of tools, not the whole admin API.
- **Safety is enforced by the server, not by the agent's discipline.** Deployments may only point at hosts in a registry; groups are allow-listed; every control call is audited. It checks the engine before adding, refuses to empty a pool by accident, backs up before every change, verifies it and rolls back what it touched if it fails.
- **Monitoring is not part of this.** [hermes-stats-dash](https://github.com/pclarytx10/hermes-stats-dash) already shows live health, cooldowns and routing history. This tool reports *configured* pool state and verifies it.

## Requirements

- Python 3.9 or newer, standard library only. Runs as a normal user, next to the proxy.
- LiteLLM with `store_model_in_db: true` and its deployments stored in the database. Models defined in `config.yaml` can be listed but never changed through the proxy's API. Tested on LiteLLM 1.113.1. See the plan for the migration and for the API behaviors this relies on.

## Read tools

| Tool | What it does |
|---|---|
| `get_pool` | Every group and deployment: id, host, weight and configured share, concurrency, timeouts, the capability flags that are on, database or YAML source, warnings, and a routing/retry/affinity summary |
| `get_deployment` | One deployment in full, with its group peers |
| `list_hosts` | The host registry, who uses each host, deployments whose `api_base` is not registered, and the managed groups |
| `check_pool` | Verify, changing nothing: each engine is asked directly whether it serves the declared model; with a test key, one tiny chat pinned to each deployment (`model` = its `model_info.id`) must come back from that deployment |
| `get_audit_log` | Recent audited calls (control calls and rejected logins) |

## Control tools

Only a `control` token sees or can call these. All accept `dry_run`, which returns the plan, what is left of the group, session-affinity effects and a post-swap checklist, and changes nothing.

| Tool | What it does |
|---|---|
| `add_deployment` | Checks the engine serves `served_model`, adds at weight 0 by default, verifies. A retry does not create a duplicate |
| `set_weight` | Changes a weight. Refuses to leave every deployment in a group at 0 |
| `drain`, `restore` | Weight to 0 and back, remembering the old weight. In-flight requests are not interrupted or reported |
| `remove_deployment` | Removes one. The last in a group, or the only one with a weight above 0, needs `confirm_outage: true` |
| `restore_backup` | Puts named deployments back as a backup had them, only if nobody else changed them since |

Every change is made one at a time: export to `state_dir/backups` (without credentials), write, wait for the proxy to show it, verify (engine check and a chat pinned to the deployment), and on failure restore only what the call touched. If someone else changed a deployment meanwhile, nothing is overwritten and the fields that differ are reported. Deployments defined in `config.yaml`, or on an unregistered `api_base`, are refused. Settings are limited to weight, concurrency, timeouts, token limits and capability flags; `api_base` and the backend key come from the host registry.

Deployment ids are `<host>-<group>`; set `group_aliases` (for example `{"model-a": "a"}`) to use a short name instead. Optional settings: `verify_timeout` (seconds, default 30), `control_calls_per_minute` (per token, default 20, dry runs included).

No tool ever returns a key. Output is built from a whitelist of fields, and the audit log redacts credential-shaped values.

## Setup

```bash
cp config.example.json ~/litellm-pc-mcp/config.json     # edit: proxy URL, groups, host registry
install -m 600 /dev/null ~/litellm-pc-mcp/admin.key      # put the proxy admin key in it (see below)
python3 -m litellm_pc_mcp --check-config                 # validates the config and key file permissions
python3 -m litellm_pc_mcp --make-token claude --scope read
python3 -m litellm_pc_mcp                                # listens on 127.0.0.1:8091
```

- **Checking a running install.** `--check-config` also binds the listening port, so while the service is running it fails with `Address already in use`; add `--port` with a spare number.
- **Admin key.** `admin_key_file` holds one proxy-admin credential, readable only by the service user (the tool refuses a file that group or others can read). A dedicated admin virtual key is preferable to the master key if your LiteLLM allows one with the needed model routes; this has not been verified.
- **Test key.** `test_key_file` is optional: a virtual key used only for pinned chats (`check_pool` and the verification after a change). Its model list must hold each managed group **and every deployment id** (`<host>-<group or alias>` for every registry host, plus any existing ids): LiteLLM answers 403 to a chat pinned to an id the key does not list, even if it allows the group (seen on 1.113.1). Without it, `check_pool` still checks every engine and says chat checks were skipped. Never use the admin key here.
- **Host registry.** `hosts` lists the only `api_base` values deployments may use. Optional per-host `api_key_file` is for engines that check a key; it is never returned.
- **Port.** 8091 is the default so it does not collide with the proxy (8080), a telemetry collector (8082) or inference-control's status page (8090).

Add the server to a client:

```bash
claude mcp add --transport http litellm-pools http://<host>:8091/mcp --header "Authorization: Bearer <token>"
```

Tokens are shown once and stored as a hash in `tokens.json` (mode 600). `--list-tokens`, `--revoke-token NAME`. A token's scope cannot be changed: revoke and make a new one. Claude Code keeps the token in plain text in `~/.claude.json`, and over plain `http` it crosses the network unencrypted, so use a trusted network or put TLS in front. A Tailscale network works: set `listen_host` to the server's Tailscale address and point clients at that same address. Native HTTPS is not built yet ([issue 2](https://github.com/pclarytx10/litellm-pc-mcp/issues/2)). Ten failed token attempts from one address lock it out for five minutes.

## Files

| File | Purpose |
|---|---|
| `litellm_pc_mcp/config.py` | Config parsing and validation, key-file rules |
| `litellm_pc_mcp/litellm_api.py` | Clients for the proxy and for an engine's `/models` |
| `litellm_pc_mcp/pool.py` | `get_pool`, `get_deployment`, `list_hosts`, `check_pool` |
| `litellm_pc_mcp/control.py`, `catalog.py` | The control tools and the settings they accept |
| `litellm_pc_mcp/changes.py`, `impact.py` | Backup, verify, scoped rollback; what a change will do |
| `litellm_pc_mcp/mcp.py` | Tool registry, argument validation, scope checks, JSON-RPC |
| `litellm_pc_mcp/tokens.py`, `audit.py` | Scoped tokens, JSON-lines audit log with redaction |
| `litellm_pc_mcp/server.py` | HTTP front end (`POST /mcp`, `GET /health`) and token commands |
| `tests/` | Unit tests against a fake proxy and fake engines: `python3 -m unittest discover -s tests -t .` |

## Testing

The unit tests use a fake proxy, so they prove the tool's logic, not LiteLLM's behaviour. Before using the control tools on a proxy, and after upgrading it, run the integration and concurrency scenarios on a scratch proxy (never production); the header of `tests/scratch.py` says what it needs:

```bash
LPM_SCRATCH_CONFIG=~/scratch/config.json LPM_SCRATCH_MODEL=<model id> python3 -m unittest -v tests.scratch
```

## Security notes

- The tool can read your whole pool configuration, including internal addresses. Treat tokens as credentials.
- `config.json`, key files, `tokens.json`, `audit.jsonl` and backups are runtime state and are in `.gitignore`. Keep real host names and addresses out of the repository; use placeholders in examples.
- No free-form input reaches the proxy: arguments are typed and strictly validated, and deployments can only point at registered hosts.

## Licence

MIT, see [LICENSE](LICENSE).
