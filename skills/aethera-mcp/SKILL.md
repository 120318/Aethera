---
name: aethera-mcp
description: Operate and diagnose Aethera media library, subscriptions, downloads, danmu, and subtitles via the Aethera MCP endpoint (/mcp) or an OpenViking MCP proxy. Use when searching media, checking missing episodes/danmu/subtitles, inspecting download tasks or scheduler jobs, managing subscriptions, or triggering danmu/subtitle generation.
---

# Aethera MCP Operations Skill

Use Aethera's Streamable HTTP MCP endpoint (`/mcp`) — either directly or through an MCP proxy such as OpenViking (`find_mcp_tools` / `invoke_mcp_tool`) — to inspect and operate an Aethera instance safely.

## Authentication & Scopes

Aethera `/mcp` uses Bearer tokens configured via environment variables on the backend:

- `AETHERA_MCP_READ_TOKENS`: Read-only access (`search_media`, `get_media_status`, `list_subscriptions`, `list_active_tasks`, `list_scheduler_jobs`, `list_recent_actions`, `list_recent_events`, `get_danmu_config`).
- `AETHERA_MCP_OPERATE_TOKENS`: Includes all read tools plus controlled write actions (`set_subscription_state`, `run_subscription`, `generate_danmu`, `fill_missing_subtitles`, `trigger_scheduler_job`).

Never print raw tokens in logs or replies. Sensitive settings (downloader passwords, API keys, cookies) are intentionally excluded from MCP tools.

## Diagnostic-First SOP

Always diagnose with read-only tools before running write tools:

1. **Resolve the exact `media_id` first**:
   - Call `search_media(query=...)` when the user only gives a title.
   - Confirm whether the item is `movie` or `tv` and note the `season_number` for TV shows.
2. **Inspect full media status in one call**:
   - Call `get_media_status(media_id=..., season_number=...)`.
   - This returns subscription state, imported library files, danmu/subtitle artifact statuses (`status`, `last_error`, `updated_at`), and active tasks.
3. **Explain failures with evidence**:
   - For missing or skipped danmu, check `artifacts` first, then `list_recent_actions(media_id=...)` and `get_danmu_config()`:
     - `last_error="no_danmu"`: provider returned zero comments (common right after premiere; `danmu.backfill` retries fresh imports every 15 minutes for 48 hours).
     - `last_error="duration_mismatch"`: fetched danmu duration did not match video duration (blocked from automatic backfill to protect sidecars).
     - Missing provider in `get_danmu_config().providers` (for example `mgtv` not enabled): inform the user which provider is missing.
   - For stalled downloads or transfers, check `list_active_tasks(media_id=...)` and `list_recent_events(media_id=...)`.

## Controlled Write Actions & Safety Guardrails

- **Read-only queries** (`search_media`, `get_media_status`, `list_*`, `get_danmu_config`): safe to run without extra confirmation.
- **Write actions**:
  - `set_subscription_state`: confirm target `media_id`, `season_number`, and `active`/`followed` intent if ambiguous.
  - `generate_danmu`: pass `episode_numbers` when only specific episodes need regeneration so unrelated episodes are left untouched. Confirm with the user before overwriting already-succeeded danmu sidecars unless explicitly requested.
  - `fill_missing_subtitles` / `run_subscription` / `trigger_scheduler_job`: run only when requested or clearly authorized as part of recovery.

## Connecting to Aethera MCP

- **Direct Streamable HTTP MCP client**:
  - URL: `http://<aethera-host>:<port>/mcp`
    - Default ports: release `compose.yaml` maps host `8173` -> container `3001`; development `docker-compose.dev.yml` maps host `8001` -> container `3001`; container-internal service address uses port `3001`.
  - Header: `Authorization: Bearer <AETHERA_MCP_OPERATE_TOKEN>`
- **Via OpenViking MCP proxy**:
  - Register the internal Aethera `/mcp` URL and Bearer token inside OpenViking so external clients (ChatGPT, Claude, Codex, Antigravity) reach Aethera through a single authenticated OpenViking gateway without exposing Aethera directly to the public internet.
