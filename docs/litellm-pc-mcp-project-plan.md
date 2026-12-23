# litellm-pc-mcp: project plan

Status: draft, not yet built (written 2026-12). litellm-pc-mcp is a small, server-side MCP tool that lets an agent change which engines and models are in a LiteLLM proxy's pools, safely. It is the "fleet and pool management" layer that [inference-control](https://github.com/pclarytx10/inference-control) lists as planned: inference-control controls one inference box; this tool controls how the LiteLLM proxy routes to those boxes.

Facts in this plan come from the READMEs of inference-control and hermes-stats-dash, from the public READMEs and security notes of the existing LiteLLM MCP projects named below, and from operating a LiteLLM 1.113.1 proxy. Anything about LiteLLM API behavior that has not been run against a real proxy is marked **unverified**. Effort figures are rough guesses. Hosts, model names and addresses in examples are placeholders (`host-a`, `host-b`, `model-a`).

## Why this project exists

**The situation.** Per-server control exists: inference-control runs on each GPU box (one active profile, a status page, GPU power limit, and an MCP endpoint). The routing layer has no equivalent. A typical LiteLLM setup defines its deployments in `config.yaml`, and changing the pool means editing that file by hand, keeping a dated backup, and restarting the proxy. Over time the file drifts from reality: weights stop matching what was intended, and comments describe machines that are gone.

**What we want to be able to do.** An agent (for example Claude) switches the model on a host through inference-control, then updates the LiteLLM pool so the new model is served and the previous model or host is taken out. The same sequence is the backbone of automated model and engine testing, where an agent switches a box to a profile, runs a benchmark through the proxy, and records the result. It also covers hosts joining and leaving the fleet.

**Existing LiteLLM MCP projects considered** (as of 2026-12, from their public READMEs):

| Project | Tools | Model deployments | Access control | Notes |
|---|---|---|---|---|
| [LiteAdmin MCP](https://github.com/BerriAI/liteadmin-mcp) (BerriAI) | 65 curated | add, list, get | user credentials, read-only mode, tool allow-list | No delete or update of a deployment, no test chat, so it cannot complete a swap on its own |
| [TETRA-2023/litellm-mcp](https://github.com/TETRA-2023/litellm-mcp) | about 113 | add, update, delete | one API key decides what every tool can do; no read-only or allow-list setting found | Includes users, organizations, credentials, MCP gateway and provider passthrough; HTTP transport has no authentication of its own (per its security notes) |
| [wklee610/litellm-mcp](https://github.com/wklee610/litellm-mcp) | every endpoint in the proxy's OpenAPI document | whatever the proxy exposes | master key | HTTP mode binds all interfaces by default |
| [ArtemisAI/LiteLLM-MCP-Server](https://github.com/ArtemisAI/LiteLLM-MCP-Server) | a handful | list, get | master key | Targets an older LiteLLM release |

These are general LiteLLM administration tools, which is a different job from the narrow one needed here. A tool that can add and delete deployments also needs guard rails that none of them provide: checking that the backend serves what is claimed, refusing to empty a pool by accident, backing up before every change, and auditing every call.

**Why not wrap an existing tool?** The closest option is putting an allow-list proxy or wrapper in front of LiteAdmin MCP, which already has a tool allow-list and read-only mode. It still lacks deployment update, delete and test chat, and the guard rails above would have to live in the wrapper anyway, so the wrapper would be most of this project. Revisit this if LiteAdmin adds those tools (**unverified** claims about all four projects: re-check their READMEs before building).

**What a purpose-built tool gives us.**
1. **A small, fixed surface** (about a dozen tools) with typed settings and limits, like `catalog.py` in inference-control, instead of a general admin API.
2. **The admin credential stays on the server.** The agent holds only a scoped token (`read` or `control`) that is stored hashed and can be revoked.
3. **Safety enforced by the server, not by the agent's discipline:** it checks that the backend serves the claimed model id before adding it, refuses to remove the last deployment of a group without an explicit outage confirmation, backs up before every change and rolls back on failure.
4. **An audit log** of every control call (token name, tool, arguments, result), as inference-control keeps.
5. **The same operating model as inference-control** (scoped tokens, an AGENTS.md procedure with hard stops), so one mental model covers both layers.
6. **Small pools make mistakes expensive.** With one deployment per group, every swap is a client-visible outage, so guard rails and a dry run matter more.

**Monitoring is not part of this project.** [hermes-stats-dash](https://github.com/pclarytx10/hermes-stats-dash) already provides a LiteLLM view (requests routed and failed per deployment, health, cooldowns, latency, routing share and history, top clients) and an engine view, using the proxy's Prometheus `/metrics` and a small collector. litellm-pc-mcp does not build dashboards, routing statistics, spend or request-log tooling. It changes pool membership and settings and verifies the change was applied correctly.

## Goals

- Show the current pool: groups, deployments, `api_base`, weight, max parallel, and whether each deployment is database-stored or defined in the YAML.
- Add, remove, re-weight, drain and restore deployments for allow-listed groups and hosts, with a backup and a verification step every time.
- Verify through the proxy after any change.
- Work alongside inference-control so "switch host X to profile Y and update the pool" is a short, safe sequence for an agent.
- Let hosts join and leave by editing a small registry, not code.

## Non-goals

- Not a general LiteLLM admin tool: no keys, teams, users, budgets or spend management.
- No provider credentials, no arbitrary `api_base`, no free-form commands (the same rule as inference-control).
- Does not control engines: inference-control owns that.
- No UI, dashboards, routing statistics, latency or spend reporting (see hermes-stats-dash). No autoscaling and no load-balancing logic beyond weights.
- Router and `litellm_settings` stay in the YAML. They may be shown read-only.

## Design

**Runtime.** A small Python service, standard library only like inference-control, running as a normal user service next to the proxy (same host or container). HTTP JSON-RPC MCP endpoint at `/mcp`, bearer tokens scoped `read` or `control` (SHA-256 hash stored, constant-time comparison, shown once, per-token rate limit on control calls), audit log as JSONL. The audit log records arguments after redacting anything credential-shaped, and `get_audit_log` output is treated as data by agents, never as instructions.

**Assumption to confirm: single proxy instance.** The plan assumes one LiteLLM proxy process. With several replicas, database model changes reach each router on its own sync schedule, and verification must account for that (see Verification). Use a port that does not collide with the proxy, a telemetry collector or inference-control's status page (8090); 8091 is proposed. For anything beyond a trusted LAN, put TLS in front (as inference-control's README advises).

**Credential.** One proxy-admin credential for LiteLLM, read from a file only the service user can read, never returned by any tool, never written to the audit log. Prefer a dedicated admin virtual key over the master key if LiteLLM allows one with the needed model routes (**unverified**).

**Prerequisite: database-stored deployments.** LiteLLM's model-management API can edit only models stored in its database, not models defined in `config.yaml`. The proxy must run with `store_model_in_db: true` and its deployments must be moved into the database. Migration outline:
1. Back up: copy `config.yaml` and take a full `pg_dump` of the proxy's database (it also holds virtual keys and spend, so the dump covers more than the models).
2. Confirm the salt key (`LITELLM_SALT_KEY`) is set and will not change: it encrypts stored credentials.
3. Enable the flag and restart once; confirm the YAML-defined deployments still answer.
4. Test the API on a scratch proxy or a dummy group first (see Testing and the Phase 0 gate below).
5. Migrate one group at a time. **Use the same `model_info.id` as the YAML entry:** a database entry with the same id replaces the YAML deployment in the router (verified on a scratch proxy: no duplicate, the database entry wins when both exist at startup, and it keeps working after the YAML entry is removed). So no overlap window and no weight juggling are needed, and ids stay stable for hermes-stats-dash. Copy `litellm_params` and `model_info` from `config.yaml` on the server (the export omits `api_key`), compare the stored values with the YAML, test through the proxy with a pinned request (see Verification), then remove the YAML entries and restart once to prove the proxy starts from the database alone.
6. Rollback: restore the backed-up `config.yaml` (flag removed, so database models are not loaded), restart, and delete the database entries afterwards.

**Phase 0 gate (go / no-go).** Proceed to building only if all of these pass on the scratch proxy:
- `model_info.id` supplied at creation is honored.
- `model_info` capability flags persist as sent.
- `weight` can be updated live, and weight 0 behaves as drain (including what happens when every deployment in a group has weight 0).
- A YAML-defined entry is refused by the management API (expected).
- The management API's export can be used to re-create a deployment: check whether `api_key` and other credentials come back masked. If they do, rollback by re-creating from the export does not work and must be redesigned (for example, keep credentials in the host registry and re-supply them on restore).
- How long a database change takes to reach the router, so verification can poll with a sensible timeout.

**Phase 0 gate results (scratch proxy on the production container, LiteLLM 1.113.1, 2026-12-19): PASSED.** Run on a second proxy (port 8089, own empty database, since removed) with `store_model_in_db: true`, pointing a dummy group `zz_test` at an existing engine.
- `model_info.id` supplied at `POST /model/new` is honored.
- `supports_reasoning`, `supports_function_calling`, `supports_vision` and `max_input_tokens` persist as sent.
- `weight` updates live through `POST /model/update` with no restart; the router used the new weight on the next request (single worker). Weight 0 drains: a deployment at 0 received no traffic while another had weight above 0.
- **All weights 0 does not cause an error:** requests still routed (to both deployments, 3 of 3 returned 200). So `drain` of the last nonzero deployment does not produce an outage by itself; keep the guard as a policy check, not as protection from a LiteLLM failure.
- **Pinning works:** a chat with `model` set to a deployment's `model_info.id` (for example `zz-test-a`) went to that deployment even at weight 0, and `x-litellm-model-id` confirmed it. This is the verification mechanism; no repeat-until-hit workaround is needed.
- **Export does not contain credentials:** `/model/info` omits `api_key`, and `/model/new` returns encrypted parameter values. Rollback must take backend keys from the host registry (or, for the first migration, from the backed-up `config.yaml`).
- YAML-defined entries are listed with `db_model: false`, and `POST /model/update` refuses them ("Model in config. Store model in db via `/model/new`"); `POST /model/delete` answers "not found in db". DB and YAML entries can coexist in one group. `db_model` is the `source` field for `get_pool`.
- A database entry with the same `model_info.id` as a YAML entry replaces it in the router (see migration step 5).
- Not tested: more than one proxy worker or replica (production runs `--num_workers 1`), so router sync delay across processes is still unmeasured. The proxy logs a scheduled `add_deployment_job` at startup, which suggests database changes are also picked up on a timer; measure this before relying on it with multiple workers.

**Production migration: DONE 2026-12-19.** `store_model_in_db: true` is set on the production proxy (LiteLLM 1.113.1). The one managed group (`model-a`, two deployments) is stored in the database with the same ids and identical parameters, and the YAML `model_list` is now empty. Two restarts, about 24 seconds each. After the second, the proxy started from the database alone, group and pinned chats returned 200, and a `reasoning_effort` request worked, so `reasoning_map.handler` still sees `supports_reasoning`. A second group had been commented out of the YAML by another change shortly before and was not migrated. Backups are kept on the proxy host (config before and after the concurrent edit, env, unit, `pg_dump -Fc`). Rollback: restore the pre-change `config.yaml`, restart, then delete the database entries through the API.

**Fallback if the gate fails.** (Not needed on 1.113.1; kept for a future version that regresses.) A restricted YAML mode: the tool edits only the deployment blocks of `config.yaml` for allow-listed groups, backs up the file, restarts the proxy and verifies. It has a longer outage per change and breaks hermes-stats-dash history at each restart, so treat it as a stopgap and decide before Phase 1 whether it is worth building.

**Host registry.** A small config listing the hosts the tool may point deployments at (name, `api_base`, optional note, and the backend `api_key` to use for that host, which may be a dummy value for engines that do not check it), for example `host-a` at `http://host-a:8081/v1`. A deployment's `api_base` and backend key must come from it, so an agent cannot aim the proxy at an arbitrary URL or supply credentials. The registry file has the same permissions as the admin credential file, and no tool returns its keys. Groups the tool may change are allow-listed as well.

**Editable settings.** Only a catalog: group name, served model id, host from the registry, weight, `max_parallel_requests`, `timeout`, `stream_timeout`, and the `model_info` capability flags (`supports_reasoning`, `supports_function_calling`, `supports_vision`). Proxy callbacks or plugins that read these flags depend on them, so they must be preserved on every add (**unverified** that the API stores them as sent).

**Tools (draft).**

| Tool | Scope | What it does |
|---|---|---|
| `get_pool` | read | Groups and deployments with configured weight, `api_base`, max parallel, source (database or YAML), and a one-line summary of session-affinity and retry settings. Live health, cooldowns and routing history are not repeated here |
| `get_deployment` | read | One deployment in full |
| `list_hosts` | read | The host registry and which hosts are currently in a group |
| `get_audit_log` | read | Recent control calls |
| `check_pool` | read | Run the verification (below) without changing anything |
| `add_deployment` | control | Add a deployment: checks the host and model id, adds, verifies. Idempotent on `model_info.id`: a retry returns the existing deployment instead of creating a duplicate |
| `remove_deployment` | control | Remove one: refuses to leave a group empty unless `confirm_outage=true`; warns when requests are in flight (see `drain`) |
| `set_weight` | control | Change weight for an existing deployment |
| `drain`, `restore` | control | Weight to 0 and back, remembering the previous weight. `drain` refuses when it would leave every deployment in the group at weight 0, and reports in-flight requests where the proxy exposes them (**unverified**); it does not interrupt them |
| `restore_backup` | control | Put only the named deployments back to their state in a named backup, after checking that current state matches what this tool last wrote (see Backup and rollback) |
| `swap_deployment` | control | **Phase 3, only if the agent sequencing `add_deployment`, `check_pool`, `remove_deployment` proves error-prone.** Replace one deployment in a group with another in a single guarded sequence (see below) |

Every `control` tool accepts `dry_run`, which returns the plan (what would change, whether a group would be left empty, session-affinity effects, post-swap checklist) without changing anything.

**Verification (before and after any change).**
1. Before adding: call the target `api_base` `/v1/models` directly and require the claimed model id to be there. Match rule: exact match on the id the engine reports; if an engine reports a path or alias instead, the registry entry may carry an explicit `served_model_id` to match against. This is the server-side check that the host really is serving what the agent says.
2. After changing: wait for the change to reach the router (poll until the proxy lists the deployment, with a timeout set from the Phase 0 measurement), then send a chat through the proxy using a dedicated test virtual key **pinned to the affected deployment**, so the result does not depend on weighted routing. The pinning mechanism is **unverified** (candidates: a per-deployment model alias or a request-level deployment selector); settle it in Phase 0. If a request cannot be pinned, the tool repeats the chat until the deployment answers or a retry limit is reached, and reports "not confirmed" rather than "ok". Confirm the response came from the intended deployment with `x-litellm-model-id` (**unverified**; fall back to the proxy's request log). The tool keeps no routing history of its own.
3. On any failure: roll back only the deployments this call touched (below), re-verify, and report.

**Backup and rollback.** Before every control call, export all deployments through the management API to a timestamped JSON file in a `0700` backup directory (`0600` files; if the Phase 0 check shows exports contain credentials, treat the directory as secret and keep the retention short). The tool also records, per call, the state it expects the touched deployments to be in afterwards.
- **Scoped rollback.** Rollback re-creates or removes only the deployments this call touched. It never replaces the whole pool, so a concurrent change made through the LiteLLM UI or another tool is left alone.
- **State check before restore.** Before any restore, compare the touched deployments' current state with what this tool last wrote. If they differ, someone else changed them: stop, report the difference and do not overwrite.
- **Credentials on restore** come from the host registry, not from the export, if the Phase 0 check shows exports mask them.
- This is separate from the full database dump taken before the first migration. A lock allows one change at a time through this tool; it cannot stop other writers, which is why the state check exists.

**The swap sequence** (the agent calling the tools in order; `swap_deployment` wraps it only if Phase 3 shows it is needed):
1. Read state, state the plan (`dry_run`), and show whether the group would be left empty.
2. Back up.
3. Add the new deployment at weight 0 and verify it pinned; then drain the old one, wait for in-flight requests, shift weight to the new one and remove the old one. If the host is switched in place there is no overlap and the outage is unavoidable; say so in the plan (a single-deployment group means an outage either way).
4. Verify through the proxy.
5. On failure, roll back the touched deployments only.
6. Return a structured post-swap checklist (see the hermes-stats-dash section), not prose.

**How it works with inference-control.** Start with the agent sequencing both servers: inference-control `switch_profile` on the host, then litellm-pc-mcp `add_deployment`, which itself verifies the engine serves the right model, so a mismatch is caught on the server side. A later phase can add an optional composite tool in which litellm-pc-mcp calls inference-control (with its own control token for that host) so "switch host to profile and update pool" is one call. Decide after the first version has been used.

**Interaction with LiteLLM features.** Session affinity (for example `deployment_affinity_ttl_seconds`) keeps a session on its deployment; removing a deployment forces a full re-prefill for sessions bound to it, which the tool should say in its plan output. Router settings (routing strategy, retries, cooldowns) stay in the YAML.

## Integration with hermes-stats-dash (existing monitoring)

Facts from its README that constrain this project:
- **Deployment identity.** It identifies a deployment by `model_info.id` in LiteLLM's config, and labels rows with a configured engine's label where the id equals the engine's id; otherwise it shows the raw id and says so. Rule for `add_deployment`: the `model_info.id` must follow one naming convention (host plus model alias, for example `host-a-model-a`) and stay stable across swaps of the same host, so history lines up. Deleting and re-adding with a new id starts a new series.
- **Proxy settings it depends on.** `litellm_settings.callbacks: ["prometheus"]` must stay in the YAML (this project does not touch router and settings configuration). `/metrics` needs its own key, which is not shared with this tool.
- **Engine and model mapping.** Its Setup page keeps a model map from hermes models to engines. After a swap changes which model a host serves, that map may need updating (it warns about an engine with no models mapped). This is a post-swap checklist item returned as a structured field in the tool result (for example `post_swap_checklist: [{item, reason}]`) and in `dry_run` output. Editing hermes-stats-dash configuration is out of scope.
- **Restarts.** A proxy restart shows as a break in its charts, not a spike. A database-stored change needs no restart, which also keeps the history clean.
- **Optional later integration (read-only).** After a change the tool could read hermes-stats-dash's `GET /api/litellm/live` to confirm traffic is reaching the new deployment. Not in the first version; the tool must work without it.

## Testing

- **Unit tests** against a fake LiteLLM server (as inference-control tests its launcher without a real engine): catalog limits, guard rails, backup and rollback paths, audit entries, token scopes.
- **Integration tests on a scratch LiteLLM**, not production: a second proxy instance on another port with a separate scratch database and a dummy group such as `zz_test` pointing at an existing engine. Run add, re-weight, drain, remove and a forced failure.
- **One production dry run** in a quiet window: swap a group to itself (no change in behavior) and confirm the audit log, backup and response header or request log all line up.
- **Verify the unverified (this is the Phase 0 gate):** that `model_info.id` supplied at creation is honored, that `model_info` flags persist, that `weight` can be updated live and weight 0 drains, what the API returns for a YAML-defined entry (expected: refused), whether exports mask credentials, how long a change takes to reach the router, and how to pin a test request to one deployment.
- **Concurrency tests:** change a touched deployment by hand mid-call and confirm rollback stops with a report instead of overwriting; retry `add_deployment` after a simulated timeout and confirm no duplicate.

## Phases and rough effort (guesses)

| Phase | Work | Effort |
|---|---|---|
| 0 | Prerequisites: scratch-proxy API checks and **go / no-go gate** (see Design and Testing), then database migration of production groups. Decide on the YAML fallback if the gate fails | 1–2 days |
| 1 | Read-only MVP: service skeleton, tokens, audit log, `get_pool`, `list_hosts`, `check_pool`, tests against a fake proxy | 1–2 days. **Built 2026-12-20** (v0.1.0, 40 unit tests, smoke-tested read-only against the production proxy). **Installed 2026-12-21** as `litellm-pc-mcp.service` on the litellm container (port 8091, all interfaces, plain HTTP), verified from the Mac: 401 without a token, all five tools answer, no key in any output. Open: a dedicated test virtual key for `check_pool`'s pinned chat (chat checks are skipped until then); a narrower admin key (the master key is in `admin.key` for now); a read token for the agent's client; TLS or a trusted-network decision before any control token exists |
| 2 | Control tools: add, remove, set_weight, drain, restore, scoped backup and rollback, dry run, guard rails; scratch-proxy integration and concurrency tests | 4–7 days. **Built 2026-12-21** (v0.2.0, unit-tested against a fake proxy). **Scratch proxy 2026-12-22: all 7 scenarios passed** on LiteLLM 1.113.1 (duplicate id refused; update merges). Finding: a test key must list every deployment id, not only the group, or pinned chats get 403. **Installed 2026-12-22** (v0.2.0, read token only) with a test key limited to the managed group and its deployment ids, and `group_aliases` set; checked after the restart: 401 without a token, pool unchanged, pinned chat passes, no key in journal or audit log, proxy not restarted. v0.1.0 app and config kept beside it for rollback. **Transport decided 2026-12-22:** plain HTTP over Tailscale, as inference-control does; the service listens only on its Tailscale address, and native HTTPS is a later enhancement ([issue 2](https://github.com/pclarytx10/litellm-pc-mcp/issues/2)). Open: a control token; the first production change (dry run first) |
| 3 | Swap integration: the AGENTS.md procedure with hard stops, one production dry run; `swap_deployment` and the optional composite with inference-control only if needed | 2–3 days |
| 4 | Hardening: TLS guidance, token rotation, docs, release | 1–2 days |

## Success criteria

- An agent completes a swap on a throwaway group with no manual steps, and a forced verification failure rolls back cleanly (touched deployments only; a concurrent manual change is not overwritten).
- No admin credential or backend key is visible to the client or in any tool output or log.
- Every control call appears in the audit log with the token name.
- A production swap is performed once, with the outage window measured. **Targets (to confirm before Phase 2):** a swap with overlap causes no failed client requests; an in-place swap outage is under 2 minutes; verification finishes within 60 seconds of the change; rollback finishes within 60 seconds of a failure. Adjust these numbers after the Phase 0 measurements.
- The manual edit, backup and restart routine is no longer needed for pool swaps.

## Risks and open questions

- **Database migration.** Nothing here works on deployments defined in the YAML. Enabling database models needs a restart, and the proxy's database also holds virtual keys: back up first.
- **LiteLLM API behavior is unverified** on the points listed under Testing, and the Phase 0 gate may fail; the fallback is the restricted YAML mode. Proxy upgrades can change management endpoints, so pin the tested LiteLLM version in the docs and re-run the gate checks on upgrade.
- **Concurrent writers.** The tool's lock covers only its own calls. Others (the LiteLLM UI, another MCP) can change the pool mid-call; scoped rollback and the state check limit the damage but do not prevent it.
- **Single instance assumed.** Multiple proxy replicas would sync database changes on their own schedules and make verification harder; confirm the deployment topology.
- **One admin credential on the server** is still a single point of exposure. Mitigate with file permissions, scoped tokens and the audit log.
- **Where it runs.** Next to the proxy shares that host's or container's lifecycle (for example, a container that does not restart after a host reboot takes the tool down with it).
- **Composite swap.** Whether litellm-pc-mcp should hold inference-control tokens. That widens its blast radius; the first version does not.
- **Release.** MIT licence, matching inference-control. No secrets, addresses or host names in the repository, in line with inference-control's AGENTS.md rules.
