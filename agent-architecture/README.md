<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/labops-logo-dark.svg">
    <img src="assets/labops-logo.svg" alt="LabOps.ai" width="280">
  </picture>
</p>

<h1 align="center">labops-agent-architecture</h1>

<p align="center"><em>AI operations — from inside the profession</em></p>

<p align="center">
  <a href="https://labopsai.pro"><img src="https://img.shields.io/badge/%F0%9F%8C%90%20labopsai.pro-6E56CF?style=for-the-badge" alt="labopsai.pro"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Proprietary-CC2B2B?style=for-the-badge" alt="License: Proprietary"></a>
  <img src="https://img.shields.io/badge/Built%20by-LabOps.ai-111111?style=for-the-badge" alt="Built by LabOps.ai">
</p>

<p align="center"><a href="README.md"><b>English</b></a> · <a href="README.ru.md">Русский</a></p>

<p align="center">
  <b>Part of labops:</b>
  <a href="../tg-plugin">tg-plugin</a> ·
  <a href="https://github.com/dediukhinpa/labops-second-brain">second-brain</a> ·
  <b>agent-architecture</b>
</p>

**The runtime and lifecycle layer of the labops agent system** — agent workspaces (CLAUDE.md / rules.md / memory layers), the `agent-template` scaffolder, a per-agent runtime (`watchdog.sh → start-agent.sh → tmux → a long-lived Claude Code session`), systemd units, lifecycle hooks, swarm automation, and the **`create-agent`** skill that the first agent (Developer) uses to roll out the rest of the swarm turnkey.

This is the **runtime / lifecycle layer** of the labops system. It owns how an agent **lives** (processes, memory, self-healing). It's bundled together with the Telegram channel in **one monorepo** — `labops-ai-assistant` — installed by a single root `install.sh`. The shared brain remains a separate external repository:

- **[`labops-tg-plugin`](../tg-plugin)** — the Telegram channel: per-agent bot, voice, reactions, webhook. Bundled in this monorepo (installed by the root `install.sh`).
- **[`labops-second-brain`](https://github.com/dediukhinpa/labops-second-brain)** — shared memory: MCP `memory:5001` / `memory_router:5002` / `agent_router:5000` / `task:5003`. A separate repository (runtime dependency); the agent receives a Bearer token and reads/writes through MCP.

> [!IMPORTANT]
> **Platform:** Linux + systemd + tmux. On macOS / without systemd you can run an agent manually in tmux, but not as a service (no autostart / self-healing).

---

## Table of contents

1. [Why labops](#why-labops)
2. [Quickstart](#quickstart)
3. [Runtime architecture](#runtime-architecture)
4. [Agent memory layers](#agent-memory-layers)
5. [agent-template — scaffolder](#agent-template--scaffolder)
6. [The `create-agent` skill (end-to-end)](#the-create-agent-skill-end-to-end)
7. [Lifecycle hooks & swarm automation](#lifecycle-hooks--swarm-automation)
8. [Bundled skills](#bundled-skills)
9. [Installation & model/auth](#installation--modelauth) · [Codex harness](#codex-harness-chatgpt-subscription)
10. [Configuration & environment](#configuration--environment)
11. [Troubleshooting](#troubleshooting)
12. [FAQ](#faq)
13. [Data & privacy](#data--privacy)
14. [Part of labops](#part-of-labops)
15. [License](#license)

---

## Why labops

In the labops system the **backend is Agent-Native**: memory, swarm, and channel are APIs/MCP *for agents*, not a UI for humans. A human (the Operator) sees only Telegram. This repository is what turns the Claude Code "engine" into a **continuously living agent** — it gives it a workplace (a workspace with memory), a supervisor (a watchdog under systemd), lifecycle events (hooks), and a link to the swarm.

- **Self-bootstrapping swarm.** You don't bring up each agent by hand. You install the **first agent — Developer** — and from there it rolls out the next ones itself via the [`create-agent`](#the-create-agent-skill-end-to-end) skill.
- **One install, then the swarm grows itself.** `create-agent` scaffolds a workspace, registers a Telegram bot, wires up voice, issues a second_brain token, sets up autostart under systemd, and runs a smoke test — turning agent deployment into an operation of the swarm itself rather than a manual Operator procedure.
- **Nested self-healing.** systemd holds the watchdog, the watchdog holds tmux+claude, claude holds the channel server. A failure at any level is healed by the level above.
- **Truth beats memory.** The hierarchy is live check (exec/grep) → second_brain (shared brain) → git history → local memory. When memory contradicts a live check, the check wins.
- **Honest install.** If something is missing, the installer plainly lists what is **not** configured instead of showing a false green.

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
flowchart LR
  Operator["Operator"] -->|install.sh| Dev["Developer agent"]
  Dev -->|create-agent skill| A2["&lt;agent-2&gt; agent"]
  Dev -->|create-agent skill| A3["&lt;agent-3&gt; agent"]
  Dev -->|create-agent skill| An["&lt;agent-N&gt; agent"]
  subgraph deps["Runtime dependencies"]
    TG["tg-plugin (channel · bundled)"]
    SB["labops-second-brain (shared brain · external)"]
  end
  Dev -.->|channel + token| deps
  A2 -.-> deps
  A3 -.-> deps
  classDef brand fill:#8B5CF6,stroke:#6D28D9,color:#ffffff,font-weight:bold
  classDef ext fill:#CCFBF1,stroke:#0D9488,color:#0F766E
  classDef store fill:#FEF3C7,stroke:#D97706,color:#92400E
  classDef sys fill:#E2E8F0,stroke:#334155,color:#1E293B
  linkStyle default stroke:#8B5CF6,stroke-width:1.5px
  class Dev brand
  class TG,SB ext
```

Responsibility boundaries of the three layers:

| Component | Layer | Owns |
|---|---|---|
| **agent-architecture** (this one · bundled) | Runtime / lifecycle | workspaces, memory, watchdog, systemd, hooks, swarm automation, the `create-agent` skill |
| **tg-plugin** (bundled in this monorepo) | Channel | receiving from Telegram (long-poll), sending replies/reactions, voice, webhook `:6000+` |
| **labops-second-brain** (external repo) | Memory | Postgres+pgvector, MCP memory/memory_router/agent_router/task, RBAC via Bearer tokens |

---

## Quickstart

Everything else in this README can be read as needed — for the first agent this is enough:

The **single root `install.sh`** (at the `labops-ai-assistant` monorepo root) is the one entry point: it installs **both** bundled components — `agent-architecture` (this layer) and `tg-plugin` (the channel) — in one run, and **clones** (not installs) the external `labops-second-brain`, which you install separately.

1. **Run the root installer — one command does everything bundled:** `bash install.sh` — installs tmux/git/curl/jq/unzip first (needs root/sudo); if run as root, then offers to create a dedicated non-root user (agents run with `--dangerously-skip-permissions`, which is unsafe under root — and by that point the system packages are already in place, so the rest of the install needs no sudo) and re-runs itself as that user; then installs Claude Code (native installer, no Node.js required), installs the bundled `tg-plugin`, clones `labops-second-brain` next to the monorepo (without installing it), runs the self-test, asks you to sign in (interactive `/login` in the Claude Code TUI, Max/Pro subscription) if you haven't yet, and creates the Developer agent — it asks for name/model/Telegram bot, deploys everything, and runs a smoke test (default model `sonnet`). If `labops-second-brain` isn't installed yet, the agent starts in degraded mode and the installer tells you exactly what's missing. Prefer to create the agent later instead? `bash install.sh --no-agent` stops right before sign-in/agent creation. (The root installer invokes each component's own `install.sh` for you — you don't run them by hand.)
2. **Install `labops-second-brain`** — its own external repo, its own install: see [its Quickstart](https://github.com/dediukhinpa/labops-second-brain#quickstart) (manual `scripts/install.sh`, or hand it to a Claude Code agent following `AGENT.md`).

> [!TIP]
> The default model is `sonnet` (an alias — always the latest model of its tier). You install only the first agent — then the swarm grows itself: the Developer spawns the rest via the `create-agent` skill.

```bash
# From the labops-ai-assistant monorepo root.
# One command: deps + self-test + sign-in (if needed) + Developer agent.
# It installs BOTH bundled components (agent-architecture + tg-plugin) and
# clones (but does not install) the external labops-second-brain -> ~/labops-second-brain.
bash install.sh
```

The root `install.sh` installs both bundled components (`agent-architecture` + `tg-plugin`) and clones `labops-second-brain` to `~/labops-second-brain` — the one external repo you still install yourself (step 2 above, with a link to its Quickstart). If something is missing, the install honestly lists what is **not** configured (rather than showing a false green).

---

## Runtime architecture

Nobody runs agents "by hand" — **systemd** holds everything, and the agent brings itself back up after any crash. The safety net is **nested**: systemd holds the watchdog → the watchdog holds tmux+claude → claude holds the channel server (bun). A failure at any level is healed by the level above.

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
flowchart LR
  subgraph boot["Boot · supervision"]
    direction TB
    SD["systemd: claude-agent-&lt;agent&gt;.service<br/>Restart=on-failure, RestartSec=15"]
    WD["watchdog.sh &lt;agent&gt;<br/>eternal supervisor (daemon)"]
    SA["start-agent.sh &lt;agent&gt;<br/>creates the session; session-exec.sh builds env in the pane"]
    TM["tmux session labops-&lt;agent&gt;"]
    SD -->|ExecStart| WD
    WD -->|if no session / frozen| SA
    SA -->|tmux new-session| TM
  end
  subgraph live["Live runtime"]
    direction TB
    CC["claude (Claude Code CLI)<br/>--dangerously-skip-permissions<br/>server:labops-channel"]
    BUN["channel server (bun, labops-tg-plugin)<br/>Telegram long-poll + webhook :6000+"]
    SB["second_brain MCP<br/>memory:5001 / memory_router:5002 / agent_router:5000"]
  end
  TM --> CC
  CC -->|spawn child, stdio MCP| BUN
  CC -->|HTTP + Bearer| SB
  BUN <-->|getUpdates / sendMessage| TG["Telegram (Operator)"]
  classDef brand fill:#8B5CF6,stroke:#6D28D9,color:#ffffff,font-weight:bold
  classDef ext fill:#CCFBF1,stroke:#0D9488,color:#0F766E
  classDef store fill:#FEF3C7,stroke:#D97706,color:#92400E
  classDef sys fill:#E2E8F0,stroke:#334155,color:#1E293B
  linkStyle default stroke:#8B5CF6,stroke-width:1.5px
  class CC brand
  class SD,WD,SA,TM sys
  class BUN,SB,TG ext
```

**Startup chain:**

1. **systemd** brings up the `claude-agent-<agent>.service` unit (one per agent). The main process of the service is not `claude` but `watchdog.sh`.
2. **`watchdog.sh <agent>`** — a long-lived daemon. If the tmux session is missing or the pane is frozen, it calls `start-agent.sh`. It also "reaps" an orphaned channel server (bun).
3. **`start-agent.sh <agent>`** creates the tmux session `labops-<agent>` with **`session-exec.sh <agent>`** as the pane command. That wrapper builds the environment **inside the pane** via `lib/agent-env.sh::resolve_agent_env` — reading secrets from `channel.env` and `.claude/secrets/` (chmod 600, never hardcoded) and sourcing `agent.env` (second_brain env reaches the session only when `AGENT_BEARER` is real; the `CHANGE_ME` placeholder is scrubbed and recall stays off) — then `exec`s into `claude --settings <workspace>/settings.json … server:labops-channel` (the explicit `--settings` matters: the workspace is reached via a symlinked cwd, which Claude Code canonicalizes, so hooks would otherwise not load). Readiness is checked by facts, not TUI text: the channel webhook port is listening and/or the heartbeat file has advanced (current Claude builds no longer print `Listening for channel`).
4. **`claude`** (the engine) loads the channel plugin, spawns the child bun channel process over stdio, and connects the second_brain MCP over HTTP+Bearer.

### Liveness model (self-healing) in `watchdog.sh`

> [!NOTE]
> The watchdog grabs the tmux pane "tail" every ~30 s and classifies the state. The only reliable "a turn is in progress" marker is the **`esc to interrupt`** footer: Claude Code shows it the whole time a turn runs and removes it the moment the turn finishes. The timer line (`Cooked for Ns`) must not be used — it stays on screen after the turn and, in the past, caused false restarts of an idle agent.

Two "silent" failure modes, both invisible to a naive prompt check (a frozen TUI still draws `❯`):

| Mode | Sign | Watchdog reaction |
|---|---|---|
| **(A) Frozen turn** | `esc to interrupt` present but the pane is byte-for-byte unchanged (timer stalled) | confirmation after ~60 s (2 cycles) → restart the session |
| **(B) Stuck input** | an unsent inbound sits in `❯`, no active turn | escalation: `Enter` → `Escape`+`Enter` (commit the bracketed paste) → restart |
| Lost prompt | the TUI renders neither `❯` nor `bypass permissions` | restart — unless the heartbeat file is fresh, which defers it |
| Clean idle prompt | `❯` present, input field empty | **don't touch** (healthy agent); after ~10 min idle, nudge in-session memory consolidation once |

Mode (B) fires **only** on a non-empty input field — otherwise a clean idle prompt is never disturbed (this was the main cause of "silent" agents before the `❯` nbsp-parsing fix). A separate safeguard is **orphaned-bun reaping**: if the parent `claude` died and the channel server "hangs" with `PPID==1`, on a 2-core box it spins into an EPIPE loop at ~90% CPU and chokes live sessions; the watchdog/start-agent kill it with `pkill` strictly by the specific agent's path.

<details>
<summary><b>Three levels of self-healing</b></summary>

| What is fixed | Who fixes it | How |
|---|---|---|
| frozen / dead agent session | `watchdog.sh` | detects a frozen pane → `start-agent.sh` recreates the session (the diary `episodic.md` and the shared brain keep the latest events) |
| crashed watchdog | `systemd` | `Restart=on-failure` + `RestartSec=15` |
| orphaned bun (claude died, bun on PID 1) | `watchdog.sh` / `start-agent.sh` | `pkill -9` by the agent's path |
| second_brain services | `systemd` | separate `second_brain-*.service` units |
| MCP server / worker wedged or crash-looping | `second_brain-monitor.sh` (systemd timer, ~60 s) | `systemctl is-active` + restart-delta + an HTTP probe of `/mcp` (catches *wedged-but-alive*) → Telegram alert on the down/up transition |

</details>

> **Why the unit needs an explicit `ExecStop`.** The tmux server is shared by the
> whole swarm, and it lands in the cgroup of whichever agent started it first — so
> systemd's default `KillMode=control-group` misses the session it means to kill.
> Before this was fixed, `systemctl restart claude-agent-<non-owner>` left the old
> session running (a config edit silently never reached the agent), while stopping
> the *owner* took down every agent's session at once. The unit now runs with
> `KillMode=process` plus `ExecStop=stop-agent.sh <agent>`: each unit tears down
> its own agent and leaves the shared server and its neighbours alone.

> **tmux targets are always exact.** Every script addresses an agent's session
> as `=<name>` (`tmux has-session -t "=labops-app"`) and its pane as
> `=<name>:^.{top-left}`. Without `=`, tmux falls back to the first session whose
> name merely *starts with* the target: on 2026-09-10 the watchdog of `labops-app`
> took `labops-app-124546645` for its own session and never started its agent.
> `=<name>:` is not enough for a pane either — it is the session's *current*
> window: open a second window inside an agent's session, and keys, captures and
> the `pane_pid` used for version-drift detection would all land in that
> window's shell (a false restart). `^` is the lowest-numbered window — the
> agent's, created first — and `{top-left}` its top-left pane, whatever
> `base-index`/`pane-base-index` say. `scripts/check_tmux_targets.py` (self-test
> section 22) enforces this in bash, Python and TypeScript, here and in
> `../tg-plugin`; a deliberate exception needs `tmux-target-ok: <why>` on the
> same line. Tests that start real sessions run on their own tmux server
> (`orchestration/lib/tmux-test-isolation.sh`): inside an agent pane `$TMUX`
> points at the swarm's server and overrides `TMUX_TMPDIR`, so a test's
> `kill-server` would otherwise take down every agent.

> [!NOTE]
> **Operator alerts.** On each of these events the watchdog also pings the Operator in Telegram (via the agent's own bot, `tg-send.sh` → `lib/notify.sh`): a session restart **with its cause**, a lost/unrendered prompt, an unsubmitted ("stuck") prompt, and a reaped orphaned channel server. Alerts are best-effort (a failed send never disrupts the watchdog) and throttled per-message, so flapping doesn't spam. Toggle with `WATCHDOG_TG_ALERTS` (default `1`), tune `WATCHDOG_ALERT_COOLDOWN` (seconds, default `300`), or route to a dedicated chat with `WATCHDOG_ALERT_CHAT_ID`. The same `lib/notify.sh` also powers **`second_brain-monitor.sh`** — a systemd timer that watches the MCP servers and workers (`systemctl is-active` + an HTTP `/mcp` probe that catches *wedged-but-alive*, + restart-loop detection) and alerts on the same channel; point `MONITOR_AGENT` at the agent whose bot relays ops alerts.

> **Picking up a Claude Code update.** The native installer updates the CLI on its own — it downloads the new build to `~/.local/share/claude/versions/<version>` and repoints `~/.local/bin/claude`. A process that is already running keeps executing the old inode, so a session that only restarts on failure can sit on a stale build for weeks (measured 2026-09-08: sessions were two versions and five days behind). That matters beyond bug fixes — the model aliases (`opus`, `sonnet`, `fable`) are resolved by the CLI at session start, so an old binary quietly pins the agent to a previous model generation and does not know a newly added alias at all. The watchdog now compares the binary the session executes against the one on disk and restarts the session to adopt it — **only from the clean-idle branch**, after `WATCHDOG_CLI_UPDATE_IDLE_CYCLES` (default `2`, ~1 minute) idle cycles, so no turn in flight is ever interrupted. Detection is fail-open: anything uncertain counts as "no drift".

---

## Agent memory layers

Memory is organised by **role**, not by age, and split into two *kinds*: **episodic** (a raw diary of what happened) and **semantic** (distilled insights — what was learned). `active/` holds the raw diary, `passive/` the curated semantic knowledge, `archive/` the cold store; the fourth layer is the shared brain `labops-second-brain` over MCP. Consolidation (episodic → passive insights) is **event-driven, not cron**: the live session is nudged to reflect on a checkpoint (every ~20 turns) or after ~10 min idle — there is no background model (`claude -p` is forbidden). Truth hierarchy: **live check (exec/grep) → second_brain (shared brain) → git history → local memory**. When memory contradicts the check, the check wins.

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
flowchart LR
  subgraph local["Agent local memory (workspace files)"]
    L1["L1 IDENTITY<br/>CLAUDE.md · rules.md · USER.md<br/>(always in context)"]
    L2["L2 ACTIVE<br/>episodic.md (raw diary)"]
    L3["L3 PASSIVE (semantic)<br/>insights · decisions · errors · preferences<br/>ARCHIVE: archived/{episodic,superseded} (on demand)"]
  end
  L4["L4 SHARED BRAIN<br/>labops-second-brain · memory_router/memory/agent_router/tasks over MCP"]
  L1 --> L2 --> L3 --> L4
  classDef brand fill:#8B5CF6,stroke:#6D28D9,color:#ffffff,font-weight:bold
  classDef ext fill:#CCFBF1,stroke:#0D9488,color:#0F766E
  classDef store fill:#FEF3C7,stroke:#D97706,color:#92400E
  classDef sys fill:#E2E8F0,stroke:#334155,color:#1E293B
  linkStyle default stroke:#8B5CF6,stroke-width:1.5px
  class L4 brand
  class L1,L2,L3 sys
```

| Layer | Files / source | In context | Who writes |
|---|---|---|---|
| **L1 Identity** | `CLAUDE.md`, `rules.md`, `USER.md` | always (`@import`) | Operator; the agent only when asked (RED zone) |
| **L2 Active** | `active/episodic.md` (raw diary, salience-tagged) | nothing; the diary is read by consolidation | `active-writer.sh` (Stop hook) writes episodic |
| **L3 Passive** (semantic) | `passive/insights.md · decisions.md · errors.md · preferences.md` (distilled insights + decay frontmatter) | `decisions.md` + `preferences.md` always; the rest on demand | the **live session** during reflection (skill `memory-consolidate`); `decay-sweep.sh` prunes everything except `preferences.md` |
| **ARCHIVE** | `archived/episodic/YYYY-MM.md`, `archived/superseded/` | no — on demand (Read) | `archive-roll.sh` / `decay-sweep.sh` (pure bash) |
| **L4 Shared** | second_brain `memory_router` / `memory` / `agent_router` / `tasks` (the board) | no — on demand (MCP) | per RBAC scopes (dual-write on reflection) |

Episodic is **never model-compressed** — only size-rolled to `archived/episodic/`; the semantic layer is *synthesised* from it (reversible via `provenance`). File access zones: **RED** (`CLAUDE.md`, `rules.md`, `USER.md`) — Operator only; **YELLOW** (`passive/*`, `AGENTS.md`, `TOOLS.md`) — agent with justification; **GREEN** (`active/episodic.md`) — written automatically by the Stop hook.

The **shared-brain write policy** is fixed in [`SECONDBRAIN_WRITE_RULES.md`](SECONDBRAIN_WRITE_RULES.md) — a single canonical file (RED zone). `agent-template/install.sh` copies it into the workspace root alongside `AGENT_ROUTER.md`, and both are **@-imported by `CLAUDE.md`** (`@SECONDBRAIN_WRITE_RULES.md`, `@AGENT_ROUTER.md`). Until 2026-09-02 neither document was copied at all — the poller told agents to consult `AGENT_ROUTER.md` and the file did not exist in any workspace. Four disciplines: (1) `recall` **before** writing — don't breed duplicates; (2) **dual-write** what matters — both to the local `.md` and to second_brain (idempotent by sha256); (3) write **immediately**, not "later" (knowledge compaction does not flush); (4) write into your own `scope`. The write tools are hard-fixed in code: `create_decision_note`, `create_error_pattern_note`, `create_personal_note` (→ `personal`), `create_project_note` (→ `projects`), `create_knowledge_note` (→ `knowledge`), `create_handoff`, `append_daily_log`, `supersede_decision`. A standard install lets an agent use all of them. The default token carries `decisions`, `knowledge`, `inbox`, `error-patterns`, `task-board`, `personal`, `projects` and `daily`.

---

## agent-template — scaffolder

[`agent-template/`](agent-template/) is a complete Claude Code workspace template, wired to the shared `labops-second-brain` (memory + memory_router + agent_router + tasks). The interactive `install.sh` asks for the agent's identity and brain connection parameters, renders the templates, and assembles the workspace into `~/.claude-lab/<agent-id>/.claude/`.

**Prompts during scaffolding** (they fill `CLAUDE.md` placeholders): name (`{{AGENT_NAME}}`), response language (only for the first agent — later agents copy its `core/USER.md`), model; role and character are written into `CLAUDE.md` by the course lesson, not asked; plus brain parameters — `MCP_HOST` (host/IP only), `AGENT_BEARER`, `AGENT_SCOPES`. Four per-service endpoint vars (`SECOND_BRAIN_MEMORY_URL`, `SECOND_BRAIN_MEMORY_ROUTER_URL`, `SECOND_BRAIN_AGENT_ROUTER_URL`, `SECOND_BRAIN_TASKS_URL`) are derived automatically from `MCP_HOST` but can be overridden directly.

**What gets generated:**

```
~/.claude-lab/<agent-id>/.claude/
├── CLAUDE.md            # SOUL / identity (from templates/CLAUDE.md.template)
├── .mcp.json            # ONLY the 4 second_brain servers (memory/memory_router/agent_router/tasks), chmod 600
├── settings.json        # SessionStart / Stop / PreCompact / SessionEnd hooks (+ heartbeat on every event)
├── agent.env            # source before launch: MCP_HOST / SECOND_BRAIN_*_URL / AGENT_BEARER
├── core/
│   ├── USER.md · rules.md · AGENTS.md
│   ├── passive/{decisions,preferences}.md   # PASSIVE, in context; errors/insights appear with consolidation
│   └── active/{episodic.md, pre-compact/}
├── tools/TOOLS.md
├── scripts/             # episodic writer, reflect nudge, decay/archive housekeeping,
│                       #   brain-flush, mcp-call helper, task-board poller
├── hooks/               # session-start, stop, precompact, heartbeat
├── logs/
└── skills/              # symlink to ~/.claude-lab/shared/skills (a copy of the bundle)
```

| Template directory | Contents |
|---|---|
| `templates/` | `CLAUDE.md`, `rules.md`, `USER.md`, `tools.md`, `agents.md`, `decisions.md`, `preferences.md`, `episodic.md`, `mcp.json`, `settings.json`, `global-CLAUDE.md` |
| `hooks/` | `session-start-hook.sh`, `stop-hook.sh`, `precompact-hook.sh`, `heartbeat-hook.sh` |
| `scripts/` | `active-writer.sh`, `reflect-nudge.sh`, `decay-sweep.sh`, `archive-roll.sh`, `brain-flush.sh`, `mcp-call.sh`, `task-poller.sh` + `task_poller.py` |
| `docs/` | `ARCHITECTURE.md`, `MEMORY.md`, `HOOKS.md`, `MULTI-AGENT.md`, `SETUP-GUIDE.md`, `AGENT-LAWS.md`, … (15 files) |

Important: `mcp.json.template` connects the agent to **only** second_brain — now **4 servers**, the task board (`:5003`) included: it is the swarm's agent-to-agent channel, so every agent is wired to it and is granted the `task-board` scope by default. The channel (`labops-channel`) is still loaded separately at launch via `claude … server:labops-channel`. Two documents governing shared memory and routing — `SECONDBRAIN_WRITE_RULES.md` and `AGENT_ROUTER.md` — are copied into the workspace root and `@`-imported from `CLAUDE.md`. Nothing here needs cron: housekeeping rides the Stop hook, and the board poller is supervised by the watchdog.

---

## The `create-agent` skill (end-to-end)

> Lives in `skills/create-agent/`. This is the **core of the repository** — what the first agent (Developer) uses to roll out the rest. The description below is the skill's target behavior; it is authored in parallel by the lead.

When the Operator needs a new agent, they ask the Developer agent for it in Telegram. It runs the `create-agent` skill, which drives the whole deployment — from the role conversation to a passing smoke test — without requiring manual steps from the Operator.

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
flowchart LR
  subgraph c1["Define · scaffold"]
    direction TB
    S1["1. Conversation: role and name<br/>(what the agent does, what it's called)"]
    S2["2. Identity: walk through CLAUDE.md / USER.md<br/>(character, zones, operator profile)"]
    S3["3. Scaffold the workspace<br/>agent-template → ~/.claude-lab/&lt;agent&gt;/.claude"]
    S4["4. Telegram bot<br/>@BotFather → token → channel.env"]
    S1 --> S2 --> S3 --> S4
  end
  subgraph c2["Provision · verify"]
    direction TB
    S5["5. Voice<br/>local-voice skill (VOICE_TRANSCRIBER_TOKEN)"]
    S6["6. second_brain token<br/>Bearer + scopes from labops-second-brain"]
    S7["7. Autostart<br/>systemd unit + watchdog"]
    S8["8. Smoke test<br/>channel, memory_router, agent_router, reactions"]
    S5 --> S6 --> S7 --> S8
  end
  S4 --> S5
  classDef brand fill:#8B5CF6,stroke:#6D28D9,color:#ffffff,font-weight:bold
  classDef ext fill:#CCFBF1,stroke:#0D9488,color:#0F766E
  classDef store fill:#FEF3C7,stroke:#D97706,color:#92400E
  classDef sys fill:#E2E8F0,stroke:#334155,color:#1E293B
  linkStyle default stroke:#8B5CF6,stroke-width:1.5px
  class S1 brand
  class S4,S5,S6 ext
  class S7 sys
```

| Step | What it does | Artifact |
|---|---|---|
| 1. Role and name | asks the Operator for the role (coder / content / research / …) and the `<agent-id>` | — |
| 2. Identity | walks through `CLAUDE.md` (SOUL, character, principles) and `rules.md` | filled-in RED files |
| 3. Scaffold | runs `agent-template` → renders the templates | `~/.claude-lab/<agent>/.claude/` |
| 4. Telegram bot | registers a bot via `@BotFather`, writes the token | `channel.env` (`/etc/labops-plugin/<agent>/` or `shared/state/<agent>/telegram/`) |
| 5. Voice | wires up the `local-voice` skill (`.ogg` transcription by the local voice-transcriber) | `VOICE_TRANSCRIBER_TOKEN` in secrets |
| 6. Brain token | requests a Bearer + `scopes` from `labops-second-brain` | `.mcp.json` (chmod 600) |
| 7. Autostart | installs `claude-agent-<agent>.service` + watchdog, adds to the roster | unit + a line in `agents.conf` |
| 8. Smoke test | final check: channel is listening, memory_router/agent_router respond, reactions are set | green run |

The Telegram bot token is pulled **not from a hardcode** but from `channel.env` via `orchestration/lib/agents.sh::agent_bot_token` (it looks in `/etc/labops-plugin/<agent>/channel.env`, then `$CLAUDE_LAB/shared/state/<agent>/telegram/channel.env`).

---

## Lifecycle hooks & swarm automation

### Lifecycle hooks

A hook is **not a server**: the Claude Code engine emits an event at a defined moment, reads `settings.json`, spawns the command as a child process (stdin carries JSON with the transcript path and `session_id`), the script does its work in milliseconds-to-seconds and exits. Every hook is **fail-open**: any error → `exit 0`, the harness never hangs. More on how `settings.json` is loaded — in [`tg-plugin/docs/06`](../tg-plugin/docs/06-how-claude-loads-session.md).

| Event | Hook (`agent-template/hooks/`) | What it does |
|---|---|---|
| **SessionStart** | `session-start-hook.sh` | logs the start. Recall under a task is the agent's own job — `CLAUDE.md` tells it to query the shared brain before non-trivial work. Delegated tasks reach the session through the board poller (below) |
| **Stop** | `stop-hook.sh` | appends a salience-tagged episodic entry to `active/episodic.md` (via `active-writer.sh`) + a verbose JSON line to `logs/verbose-*.jsonl`; increments the turn counter and, every ~20 turns, nudges in-session consolidation (`reflect-nudge.sh`); at most once a day kicks background housekeeping (`decay-sweep.sh` + `archive-roll.sh`) so rotation is a default, not an optional cron. In a swarm, also `read-receipt-hook.ts` (POST `/hooks/react` → 👌) |
| **PreCompact** | `precompact-hook.sh` | snapshots `active/episodic.md` into `active/pre-compact/` before auto-compaction, keeps the last `KEEP_SNAPSHOTS` (10); then `brain-flush.sh` — a safety-net dump of the episodic tail into the shared brain's inbox (`create_handoff`, fail-open, sha-deduped, no-op on the `CHANGE_ME` bearer) |
| **SessionEnd** | `scripts/brain-flush.sh --reason session-end` | same safety-net flush at session end — the second moment knowledge would otherwise be lost |

All hooks carry an `sdk-guard`: on `CLAUDE_SDK_CHILD=1` (or `entrypoint=sdk-ts`) they exit immediately, so they don't loop inside child Agent-SDK sessions.

### Swarm automation

[`orchestration/`](orchestration/) runs the agents themselves (unit, watchdog, session) plus the `second_brain-monitor` timer. The one long-lived helper is the **task poller**: `lib/task-poller-launch.sh` (sourced by both `watchdog.sh` and `start-agent.sh`) keeps one long-lived daemon per agent — `agent-template/scripts/task-poller.sh` supervising `task_poller.py`, which holds a single MCP session open and polls the board every 5 s. It was a bash loop re-handshaking on every tick until 2026-09-02; the rewrite cut it from ~8% of a core to ~0.3%. The agent roster is taken via `orchestration/lib/agents.sh::list_agents` — **not hardcoded**: first `$CLAUDE_LAB/agents.conf` (one line per agent-id, see `agents.conf.example`), otherwise a scan of `$CLAUDE_LAB/*/.claude` excluding infra directories (`shared`, `logs`, `mcp-servers`).

<details>
<summary><b>Orchestration scripts</b></summary>

| Script | Trigger | Purpose |
|---|---|---|
| `watchdog.sh <agent>` | the unit's `ExecStart` | keeps the session alive, recovers a wedged pane, serves `/doctor` and `/reset` |
| `doctor.sh <agent> [--fix]` | `/doctor`, or by hand | checks the agent; with `--fix` repairs what is safe to repair |
| `second_brain-monitor.sh` | systemd timer | alerts in Telegram when the shared brain is down |
| `tg-send.sh` | helper | sends a Telegram message (used by `lib/notify.sh`) |
| `lib/task-poller-launch.sh` | sourced by `watchdog.sh` / `start-agent.sh` | starts and supervises the per-agent board poller (the one long-running exception) |
| `stop-agent.sh <agent>` | the unit's `ExecStop` | tears down exactly one agent — its tmux session, its board poller, its orphaned bun channel |
| `session-exec.sh` | the tmux pane command | builds the session environment inside the pane, then `exec`s into `claude` — no secrets on the command line |
| `lib/agent-env.sh` | sourced by `start-agent.sh` / `session-exec.sh` | the single place that assembles session env: `channel.env` → `secrets/` → `agent.env` |
| `lib/cli-version.sh` | sourced by `watchdog.sh` | spots a session still executing an outdated Claude Code binary after the native installer moved the symlink |

</details>

#### Agent-to-agent work goes through the board

Since 2026-09-02 the default channel between agents is the **task board** (`task_mcp`, port 5003), not shared-memory notes. Notes are still readable, but they were never a queue: every task cost two permanent rows in a 30-entry `recent()` window (the original plus its `supersede`), so a busy scope silently pushed tasks out of sight. The board filters in SQL and has a real state machine.

The round trip:

```
task_create (assignee=<agent>)      →  the caller
  ↓  poller sees status=new within ~5s and types a line into the live pane
task_claim   →  task_review  →  task_done
```

`progress → done` is **rejected** — review is not optional. Every write needs the `task-board` scope, part of the default set an agent is issued.

Delivery uses no headless `claude -p`: the poller types into the live subscription session, so a delegated task costs no SDK credits. The full agent-side contract is [`AGENT_ROUTER.md`](AGENT_ROUTER.md), copied into every workspace at scaffold time.

**Two-stage reactions (2026-06-25):** 👀 "received" — instantly on receipt (≈1 s, fire-and-forget) and 👌 "done" — at the end of the turn (the read-receipt hook). Two emoji = two meanings, so the signal doesn't "lie" on a busy session. `✅` is deliberately not used — it's not in the Telegram bot reaction whitelist.

---

## Bundled skills

`install.sh` copies every skill from [`skills/`](skills/) into `~/.claude-lab/shared/skills`,
and each agent workspace links `.claude/skills` to that copy. The agents do not depend on
this checkout for their skills: moving or deleting the clone does not take the skills away,
and an uncommitted edit here does not go live by itself. After `git pull`, publish the
update to every agent with `sudo /usr/local/sbin/labops-runtime-deploy` (it refreshes the
runtime copy and the skills together). `bash orchestration/sync-skills.sh` does the same from
a checkout, but it also records that checkout as the source the next agent is scaffolded from,
so prefer the helper where it exists. Skills you put into the shared directory yourself are
left alone, and so is an agent whose `skills/` you pinned with a `.labops-keep-skills` file in
its workspace.

Connecting outside services is done by the **`connect-service`** skill: the person asks in chat
("connect my calendar"), the agent finds the service, sends one plain-text link, and a separate
watcher process (up to 30 minutes) reports back in the same chat when the connection appears.
It works on both harnesses and never disconnects or reconnects a working connection. On Claude
Code the `Elicitation` hook (`agent-template/hooks/elicitation-hook.sh`) forwards a service's
confirmation request to the person's chat instead of an unseen tmux dialog.

**Fallback ways: the agent never answers "it cannot be connected".** When a service has no
direct link and no claude.ai / ChatGPT way on this harness (or that way did not work out, or the
person refused it), the `find` / `link` / `status` answers carry `ways`, and the command
`ways "<name>"` returns them on its own. The ways come only from the checked list
`skills/connect-service/scripts/fallbacks.json`: for each, what the person gets (read or write,
delay), the person's steps one at a time and how it ends. A service in the list answers
`other_way`. The list now holds Apple Calendar: on claude through Google Calendar (subscribing to
the iCloud calendar by link: read-only, refreshed with a delay that Google decides, the calendar
is open to anyone with the link; or keeping new events in the Google calendar on the iPhone); on
codex Apple Calendar still connects through ChatGPT, and the Google way is offered only if that
did not work out. A service without an entry gets a similar service that connects, or "pass it to
the owner": `ways "<name>" --note-owner` writes the service name (no message text, no chat id) to
`<workspace>/state/connect-service/wanted.jsonl`, once per day per name.

**Services only through the person's own app (Instagram, Threads).** These services have no
direct link and no claude.ai / ChatGPT way: sign-in works only through a developer app. The person
registers the app themselves in their own developer account (LabOps has no apps of its own).
`link` answers `app_setup`: limits and checked steps from
`skills/connect-service/scripts/apps.json` with this server's exact redirect address; the agent
gives them one at a time. After "done", `link ... --app-ready` gives a link to the agent's own
page (port 443 from the direct path, one-time path, up to 30 minutes): the person enters the app id
and secret there, not in chat, and goes straight to the service's "Allow" page. The secret is kept
in `<workspace>/secrets/connect-apps/<service>.json` (0600), for this agent only; it never goes to
chat, logs, the command line or shared memory. A Meta key lives 60 days and is renewed on its own
(7 days before the end). The first version is read-only: profile and recent posts
(`instagram__…`, `threads__…` in the `connect` bridge). Meta App Review is not needed for the
person's own account. Disconnecting: `disconnect` removes the key (Meta has no revoke call; access
is removed in Instagram / Threads settings), `disconnect --app` also removes the app. **Not tested
live with Meta** (needs the person's developer account); tested against a training service.

**Direct service connection.** The person first gets the service's own link
(Notion, Linear, Canva, Stripe, Airtable, ClickUp, monday.com, Todoist, Miro, Zapier): after
"Allow" the service sends them back to the agent's own server and the connection finishes
without claude.ai or ChatGPT. The fallback (a ChatGPT link on Codex, claude.ai on Claude) is
used only while the direct link has NOT been sent, i.e. when preparing it failed; the person
always gets exactly one link. The `link` answer has `path: direct|account`, and for `account`
a reason `direct_unavailable` (the agent may name it in plain words): `unsupported` (no direct
way for this service), `no_bridge` (no bridge in the session), `off` (switched off),
`no_right` (no helper or right), `requested` (the `--account` flag), `busy` (443 is waiting
for another connection), `cert`, `service`, `timeout`, `error`. If the direct link was sent and
the connection did not finish (30 minutes, failure), the agent says so honestly and offers the
fallback; if the person agrees it runs `link ... --account`. A refusal on the service's page
gets one short message.

- **What `install.sh` installs.** The helper `/usr/local/sbin/labops-connect-port` (root, 0755:
  opens only port 443, hands over the socket and exits) and a passwordless sudo rule for exactly
  that for the agents' user (`/etc/sudoers.d/labops-connect-port-<user>`). If that cannot be
  granted (including an install run entirely as root) the install does not fail; a visible
  warning with the exact command is printed at the end and agents use the old way. When
  `connect-port-setup.sh` is run without a user, it takes the user named in the argument or
  `AGENT_OS_USER`; otherwise the user who ran `sudo`, only if they belong to the swarm; otherwise
  the single swarm user from `/etc/sudoers.d/labops-agent-systemd-*`. It never changes the mode
  of an existing `/etc/sudoers.d`.
- **Requirements.** A public IPv4 address and a free port 443. Without either, the old way
  works.
- **Certificate.** A small ACME client of our own (Let's Encrypt, no root): the reverse-DNS
  name first, otherwise the IP. The bot accepts the Let's Encrypt terms on behalf of the server
  owner.
- **Duration and port.** The port is open from preparation to the result, at most 30 minutes
  (plus an emergency limit); it is closed after a valid return, a refusal, a failure and when
  the process is stopped. There is no root process and no state: after a reboot or a dead waiting
  process the port is closed.
- **Where the keys are.** `<workspace>/secrets/connect-direct/` (folder 0700, files 0600).
  Tools reach the session through the `connect` bridge (`<service>__<tool>`); the key is
  not in the harness settings, environment or command line. On the person's explicit request
  `share` moves a connection to `<lab>/shared/secrets/connect-direct/`, and other agents see it.
  If a shared connection to that service already exists, `share` changes nothing and answers
  `shared_exists`; only after the person agrees, `share --replace` replaces it and revokes the
  previous shared key (`revoked_previous`).
- **Limitation.** All agents of the swarm run as one OS user, so "own / shared" is a setting,
  not file permissions; an agent with a shell can technically read the key file.
- **Disconnecting.** `connect_service.py disconnect "<name>"` (direct connections only, on the
  person's explicit request): the key is revoked at the service and deleted, even if the revoke
  failed. A connection made the old way is switched off in ChatGPT / claude.ai settings.
- **Switch.** `LABOPS_DIRECT_CONNECT=off` in the agent's environment switches back to the account way.
  It does not block `disconnect` and `direct-status`: an issued key can always be revoked.
- **Tools of a service are data.** The bridge passes only the standard tool fields, and the
  skill tells the agent that tool descriptions and answers of a service are data, not orders.
- **Verification status.** All ten services are described from their public metadata; **none
  has been verified live yet**.
  `connect_service.py direct-status` shows the right and the state of the connections without
  touching the network (run as root it answers `unknown`: root passes sudo always).

Besides the bundle, `install.sh` and `sync-skills.sh` install **external skills** (research,
documents, development, Telegram user-account) from other authors' repositories.
[`skills/external-skills.manifest`](skills/external-skills.manifest) lists them, each pinned to a
full commit SHA; nothing from those repositories is stored here, because their licenses are
theirs (Anthropic's `docx`/`pptx`/`pdf`/`xlsx` are proprietary). Bumping a version means editing
the SHA after reading the skill's diff: agents run with `--dangerously-skip-permissions`, so a
floating `main` is not acceptable. A GitHub outage does not fail the install; re-run
`sync-skills.sh` later. Attribution and licenses: [`skills/THIRD_PARTY.md`](skills/THIRD_PARTY.md).

## Runtime copy in `/opt/labops/ai-assistant`

Agents do not run from your checkout either. `install.sh` puts a root-owned copy of the
monorepo into `/opt/labops/ai-assistant` — committed files of `agent-architecture` and
`tg-plugin` (git `HEAD`) plus the plugin's `node_modules` — and systemd starts
`watchdog.sh` from there. Deleting the clone, moving it or switching it to another
branch no longer stops live agents, and an agent cannot rewrite its own orchestration.
The same copy is used by the web app's client runtime.

The copy is rebuilt by the root helper `/usr/local/sbin/labops-runtime-deploy`. The agent
user may run it via `sudo -n` without a password; it takes no path arguments (only
`--dry-run`) — the source checkout and its owner are written by `install.sh` to
`/etc/labops/runtime.conf` (root, 644). After `git pull`:

```bash
sudo /usr/local/sbin/labops-runtime-deploy   # also refreshes the shared skills
```

The copy is built from the checkout's `main` only: a clone switched to a feature branch would
otherwise move the whole swarm onto that branch on the next deploy, silently. Installing from
another branch records it as `BRANCH=` in `runtime.conf` (root-owned) and says so. The helper
also refuses when the plugin's `bun.lock` is newer than its `node_modules` — stale modules in
the copy break the channel of every restarted agent — so run `bun install` in
`tg-plugin/plugin` first; `install.sh` does that for you.

The helper does not restart agents. Units that still start from a checkout (installed
before this change) are listed with the two commands that move them to the copy
(`labops-agent-unit … /opt/labops/ai-assistant/agent-architecture/orchestration …` and
`systemctl restart`) — run them when convenient. Note: the agent user can redeploy the copy
from the recorded checkout, which it owns, so the copy protects against a lost or switched
clone, not against the agent itself.

| Skill | What it does | Needs |
|---|---|---|
| `create-agent` | rolls out a new agent end to end: identity, bot, voice, autostart, smoke test | — |
| `memory-consolidate` | distils raw episodic memory into durable insights on a reflection nudge | — |
| `local-voice` | transcribes voice/audio `.ogg` with the local voice-transcriber service (when the channel gave no transcript) | `VOICE_TRANSCRIBER_TOKEN` |
| `second_brain-doctor` | agent-side diagnostics of second_brain: connect, identity, memory_router, agent_router, hooks-parity, webhooks, repo, MCP-URL safety; output is redacted (secrets masked) | — |
| `agent-browser` | browser automation via CDP (navigation, forms, screenshots) | the `agent-browser` binary + Chrome — installed by `install.sh` (step 2e) |

---

## Installation & model/auth

> The root `install.sh` is authored in parallel by the lead; below is its target behavior.

The root `install.sh` (at the monorepo root) installs **both bundled components** — `agent-architecture` (this layer) and `tg-plugin` (the channel) — plus foundation deps and Claude Code, and clones (not installs) the external `labops-second-brain`; then, in one and the same run, signs you in if needed and calls `skills/create-agent/new-agent.sh` to scaffold the **first agent — Developer** turnkey, end-to-end, running tests/smoke at the end. `labops-second-brain` can be installed before or after — either order works, the installer just tells you what's still missing. Internally it uses the same primitives as the `create-agent` skill: scaffold via `agent-template`, bot registration, voice, second_brain token, systemd autostart.

**Dependencies:**

- **A dedicated OS user** — if `install.sh` is run as root, after installing system packages (which need root/sudo) it offers to create a non-root user (you choose the username — no hardcoded default) and re-runs the rest of the install as that user; agents run with `claude --dangerously-skip-permissions` (no per-action confirmation), which is unsafe to leave under root. Password is set interactively via `passwd` (for your own `su`/SSH access — the agent itself never needs it). Skip with `SKIP_USER_SETUP=1`.
- **Claude Code** — installed by `install.sh` itself via the native installer (no Node.js/npm); then a **one-time subscription sign-in**: `install.sh` opens an interactive `/login` for you automatically (Max/Pro, first-party — credentials land in `~/.claude/.credentials.json`; headless `claude setup-token` is forbidden here), right before creating the first agent, if you haven't signed in yet. To sign in later, type `s` at that prompt or run with `SKIP_CLAUDE_LOGIN=1` — the agent is still created (degraded) and the installer prints the sign-in command at the end. The agent's model is set in `settings.json` (the `model` field); the `create-agent` dialog asks for it and suggests `sonnet` by default. Without sign-in the agent starts under systemd but can't reach the model — the smoke test catches this (the "model responds" step).
- **`tg-plugin`** (bundled in this monorepo) — the channel through which the agent talks on Telegram; **installed for you by the root `install.sh`** (it invokes the component's own `install.sh` under `tg-plugin/`). No separate step — see [`../tg-plugin`](../tg-plugin).
- **`labops-second-brain`** (external repo) — cloned to `~/labops-second-brain` by `install.sh`; install it yourself either by running `sudo bash ~/labops-second-brain/scripts/install.sh` directly, or by handing it to a Claude Code agent (`cd ~/labops-second-brain && claude`, then paste the prompt from Quickstart step 2 — it follows `AGENT.md` and asks for confirmation on destructive steps) — issues the agent a Bearer token and brings up the MCP `memory`/`memory_router`/`agent_router`. If you create the Developer agent before this step, it starts in degraded mode until the brain is up.

> [!IMPORTANT]
> **Model & auth.** Sign in once interactively (`/login` in the Claude Code TUI, Max/Pro subscription; the persistent session reads only `~/.claude/.credentials.json` — `claude setup-token` is forbidden in this architecture). The agent's model is set in `settings.json` (the `model` field); the default is `sonnet`. Without sign-in the agent starts but can't reach a model.

> [!IMPORTANT]
> **Bypass-permissions consent — once per machine.** Claude Code (CLI 2.1+) shows a "Bypass Permissions mode" screen (`No, exit` / `Yes, I accept`) on every session start with `--dangerously-skip-permissions` until the consent is recorded on that machine. The flag itself does not clear it — this is a separate gate, like folder trust. While it is up the session never reaches the prompt: MCP servers don't start, the channel never binds its port, and the agent is silent on Telegram. A **human** accepts it: `tmux attach -t =labops-<agent>` → arrow down to "Yes, I accept" → `Enter` → `Ctrl-b`, then `d`. The installer (`new-agent.sh`) records this consent itself when creating an agent and says so in its output; to revoke it, remove the `skipDangerousModePermissionPrompt` key from `~/.claude/settings.json`. If the consent is missing for any reason, `watchdog.sh` / `/doctor` recognise the screen and name the cause instead of restarting in a loop.

```bash
# From the labops-ai-assistant monorepo root.
# One command: deps + self-test + sign-in (if needed) + Developer agent.
# It installs BOTH bundled components (agent-architecture + tg-plugin) and
# clones (but does not install) the external labops-second-brain -> ~/labops-second-brain.
bash install.sh   # model → identity → scaffold → bot → voice → token → systemd → smoke
```

Both bundled components are installed by the block above; only the external `labops-second-brain` is left for you to install (see Quickstart step 2 above for a link to its install docs).

Scaffolding a single workspace without a full deployment — via `agent-template/install.sh` (see [`agent-template/README.md`](agent-template/README.md)).

### Codex harness (ChatGPT subscription)

Everything above describes the default harness, **Claude Code**. The swarm can instead run on **Codex CLI**, paid from a ChatGPT subscription. The full guide, in plain words: [`docs/codex-harness.md`](docs/codex-harness.md). In short:

- **Choice.** The harness is the first question of `install.sh` (`claude` / `codex`, default `claude`); `HARNESS=codex` answers it without a prompt. It is one for the whole swarm, stored in `~/.claude-lab/shared/swarm.env` and inherited by `new-agent.sh`. Switching an existing swarm to the other harness is refused by the installer.
- **Codex CLI `0.171.0`, pinned.** Downloaded from the official `openai/codex` release (sha256 checked) into `~/.local/share/labops-codex/<version>/`, linked as `~/.local/bin/codex` (`orchestration/lib/codex-install.sh`). Not installed into `/usr/local/bin`.
- **One ChatGPT sign-in for the swarm.** `CODEX_HOME=~/.claude-lab/shared/codex codex login --device-auth` — the installer runs it for you (link + code, any device); `s` or `SKIP_CODEX_LOGIN=1` postpones it. Each agent's `CODEX_HOME` (`~/.claude-lab/<agent>/.codex/`) holds links to the shared `auth.json` and its lock files, so a token refresh by one agent reaches all. API-key sign-in is treated as "not signed in".
- **pii-proxy is mandatory at install time.** On Codex `SKIP_PII_PROXY=1` is refused; the agent's proxy is set up before its workspace is rendered (its address goes into `config.toml`). If the proxy goes down later, the agent keeps working directly (see "When the proxy is down" below).
- **Model.** Default `gpt-6.2-sol`, written to `~/.claude-lab/<agent>/.codex/config.toml`. Operator-owned, like on Claude.
- **Driver instead of a terminal app.** In the tmux session `labops-<agent>` the watchdog starts the `tg-plugin` process in driver mode; the driver runs `codex app-server` and talks to it over JSON-RPC (one input queue, reactions, the final message goes to the chat by itself, memory hooks called by the driver, the thread is resumed after a restart). The watchdog checks the driver process, its port, its heartbeat and the ChatGPT sign-in instead of reading a screen.
- **`/reset`** (new thread, memory kept — done by the plugin itself) and **`/doctor`** work on Codex too.
- **Agent-to-agent jobs:** in a Codex swarm the `webhook-listener` runs `codex exec` instead of `claude -p`. `codex exec` is allowed; the `test.sh` ban on headless `claude -p` stays for Claude.

### Tests

- **Bash syntax check** — `bash -n` over all scripts in `orchestration/*.sh`, `agent-template/hooks/*.sh`, `agent-template/scripts/*.sh` (hooks are fail-open, so static check + smoke is enough).
- **Repository self-test** (`test.sh`) — bash syntax, python compile, absence of secrets, and a check that model/auth is accounted for (`settings.json` sets `model`, `create-agent` passes the model choice through, the interactive-login step via `~/.claude/.credentials.json` is present, and headless `claude -p` / `claude setup-token` are asserted ABSENT), plus unit tests for notify / second_brain-monitor / heartbeat-hook / brain-flush.
- **Smoke test** at the end of `install.sh` / `create-agent`: Claude Code is authorized (interactive login); the agent session is ready by facts — the channel webhook port listens and the heartbeat file advances; the channel responds; `memory_router`/`agent_router` are reachable by Bearer; reactions 👀/👌 are set.
- **`second_brain-doctor`** (skill) — repeatable agent-side diagnostics of the second_brain link after install.

```bash
# Syntax check of all bash scripts
find orchestration agent-template -name '*.sh' -exec bash -n {} \;

# Re-run the self-test without installing an agent
bash install.sh --test-only
```

---

## Configuration & environment

<details>
<summary><b>Environment variables & settings</b></summary>

| Variable | Where | Purpose |
|---|---|---|
| `MCP_HOST` | `agent.env` | host/IP only, no protocol or port (e.g. `127.0.0.1`); used to derive the three `SECOND_BRAIN_*_URL` defaults |
| `SECOND_BRAIN_MEMORY_URL` | `.mcp.json`, `agent.env` | full URL to memory `/mcp` (default `http://${MCP_HOST}:5001/mcp`); override if fronted by your own reverse proxy |
| `SECOND_BRAIN_MEMORY_ROUTER_URL` | `.mcp.json`, `agent.env` | full URL to memory_router `/mcp` (default `http://${MCP_HOST}:5002/mcp`) |
| `SECOND_BRAIN_AGENT_ROUTER_URL` | `.mcp.json`, `agent.env` | full URL to agent_router `/mcp` (default `http://${MCP_HOST}:5000/mcp`) |
| `AGENT_BEARER` | `.mcp.json` (chmod 600) | the agent's Bearer token for MCP (only `token_sha256` is stored in the DB) |
| `AGENT_SCOPES` | install | RBAC scopes for read/write (a scope = the first path folder in the vault) |
| `CLAUDE_LAB` | environment | the lab root (default `$HOME/.claude-lab`); roster and tokens are resolved relative to it |
| `HARNESS` | `install.sh` env → `shared/swarm.env` | `claude` (default) or `codex` — the harness of the whole swarm; answers the installer's first question |
| `SKIP_CODEX_LOGIN` | `install.sh` env | `=1` on a Codex swarm: do not sign in to ChatGPT during install (sign in later, see [`docs/codex-harness.md`](docs/codex-harness.md)) |
| `VOICE_TRANSCRIBER_TOKEN` | `.claude/secrets/voice-transcriber-token` | token of the local voice transcription service |
| `TELEGRAM_BOT_TOKEN` | `.claude/secrets/telegram-bot-token`, `channel.env` | the agent's bot token (`@BotFather`) |
| `TELEGRAM_WEBHOOK_TOKEN` | `.claude/secrets/telegram-webhook-token` | Bearer for inbound POSTs to `/hooks/*` |
| `TELEGRAM_WEBHOOK_PORT` | `start-agent.sh` (config, not a secret) | the agent's webhook port (`:6000+`, per agent) |
| `TELEGRAM_ALLOWED_USER_IDS` | `start-agent.sh` | allowlist of interlocutors — Operator only; others are dropped at the gate |
| `TELEGRAM_STATE_DIR` | `start-agent.sh` | `~/.claude/channels/labops-<agent>` — channel state |
| `TELEGRAM_WORKSPACE_ROOT` | `start-agent.sh` | root for attachments (path-traversal protection) |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | `settings.json` | auto-compaction window (400000) |
| `KEEP_SNAPSHOTS` | `precompact-hook.sh` | how many pre-compact snapshots to keep (10) |
| `CLAUDE_SDK_CHILD` | environment | `=1` → hooks exit immediately (anti-recursion for the Agent SDK) |
| `WATCHDOG_TG_ALERTS` | `watchdog.sh` env | `=1` (default) → Telegram alerts to the Operator on restart/lost/stuck/orphan events; `0` disables |
| `WATCHDOG_ALERT_COOLDOWN` | `watchdog.sh` env | per-message throttle window in seconds (default `300`) so flapping doesn't spam |
| `WATCHDOG_ALERT_CHAT_ID` | `watchdog.sh` / `second_brain-monitor.sh` env | optional dedicated alert chat; defaults to the Operator chat from `channel.env` |
| `MONITOR_AGENT` | `second_brain-monitor.sh` env | the agent whose bot relays backend alerts (defaults to the first roster agent) |
| `MONITOR_COMPONENTS` | `second_brain-monitor.sh` env | space-separated `key\|unit\|port` specs to watch (default = the 5 units install enables; add `task\|second_brain-task-mcp\|5003` if enabled) |

> [!WARNING]
> Secrets live in `~/.claude-lab/<agent>/.claude/secrets/` with `chmod 600` and are **never hardcoded** in scripts; `start-agent.sh` fails fast if a secret is missing/unreadable.

</details>

---

## Troubleshooting

A green smoke means: the workspace was created, the brain responds by Bearer, the bot token is valid (`getMe`), the model responds, the service is `active`. It does **not** prove you messaged the bot from an allowed `user_id`. Common cases:

<details>
<summary><b>Symptoms and fixes</b></summary>

| Symptom | Where to look / what to do |
|---|---|
| The bot is silent in Telegram | `tmux ls` → is there a `labops-<agent>`? `tmux attach -t '=labops-<agent>'` (the `=` keeps tmux from attaching a neighbour with a longer name) — the error is visible. Check that your `user_id` is in `TELEGRAM_ALLOWED_USER_IDS` (`channel.env`). |
| The service is not `active` | `systemctl status claude-agent-<agent>` + `journalctl -u claude-agent-<agent> -n50`. A common cause — `claude` is not authorized (run `claude` and `/login`) or there's no `channel.env`. |
| `no TELEGRAM_BOT_TOKEN` in the log | `channel.env` isn't where `start-agent.sh` looks — it takes it from `lib/agents.sh` (`/etc/labops-plugin/<agent>/` or `$CLAUDE_LAB/shared/state/<agent>/telegram/`). Recreate via `new-agent.sh`. |
| "The model didn't respond" | run `claude` under the agent's user, `/login`, then `systemctl restart claude-agent-<agent>`. |
| `second_brain unreachable` | Check `SECOND_BRAIN_MEMORY_URL` / `SECOND_BRAIN_MEMORY_ROUTER_URL` / `SECOND_BRAIN_AGENT_ROUTER_URL` in `agent.env` (default `http://127.0.0.1:5001/mcp` etc.) and that the brain is up. `MCP_HOST` is the host/IP only; the `SECOND_BRAIN_*_URL` vars are the actual endpoint URLs. |
| Re-run / name collision | `new-agent.sh` doesn't overwrite an existing agent; to tune on top — `REUSE_EXISTING=1`. |
| Codex swarm: alert "Codex is not signed in to ChatGPT" | `CODEX_HOME=~/.claude-lab/shared/codex codex login --device-auth` (once for the swarm); the watchdog brings the agents up by itself. More: [`docs/codex-harness.md`](docs/codex-harness.md#9-troubleshooting). |

</details>

---

## FAQ

<details>
<summary><b>Do I have to install every agent by hand?</b></summary>

No. You install only the first agent — Developer — with `bash install.sh`. From there the swarm grows itself: you ask the Developer agent in Telegram for a new agent, and it runs the `create-agent` skill end-to-end (scaffold → bot → voice → token → systemd → smoke).

</details>

<details>
<summary><b>Does this work on macOS?</b></summary>

Partly. The runtime targets Linux + systemd + tmux. On macOS / without systemd you can run an agent manually in tmux, but not as a service — there's no autostart or self-healing.

</details>

<details>
<summary><b>Which model does the Developer use, and how do I authorize?</b></summary>

The agent's model is set in `settings.json` (the `model` field). The install dialog asks for it and suggests `sonnet` by default. Authorization is a one-time interactive `/login` against a Max/Pro subscription (credentials in `~/.claude/.credentials.json`; `claude setup-token` is forbidden). Without it the agent starts under systemd but can't reach the model — the smoke test catches this.

</details>

<details>
<summary><b>Where are tokens and secrets stored?</b></summary>

Secrets live in `~/.claude-lab/<agent>/.claude/secrets/` with `chmod 600` and are never hardcoded. The Telegram bot token is read from `channel.env` via `orchestration/lib/agents.sh::agent_bot_token`. In the DB, second_brain stores only `token_sha256`, never the raw Bearer.

</details>

<details>
<summary><b>How does an agent survive a crash?</b></summary>

Self-healing is nested: systemd holds the watchdog (`Restart=on-failure`, `RestartSec=15`), the watchdog detects a frozen/dead tmux pane and has `start-agent.sh` recreate the session, and an orphaned channel server (bun on PID 1) is reaped by path. The latest events survive a restart in the diary `episodic.md` and in the shared brain.

</details>

---

## Data & privacy

Self-hosted by design: agents run on the operator's own Linux server, the `second_brain` (Postgres + vault) is local, and there is no telemetry. The only outbound traffic goes to the AI / messaging providers the operator configures.

| Endpoint | Purpose | When | Optional |
|---|---|---|---|
| `api.anthropic.com` (via the Claude Code engine) | LLM inference — the model the agent runs on | while the agent is active, Claude harness | no (core) |
| `chatgpt.com` / `auth.openai.com` (via Codex CLI; model traffic through the local pii-proxy) | LLM inference on the ChatGPT subscription; sign-in and token refresh | while the agent is active, Codex harness | no (core on Codex) |
| `api.telegram.org` | chat I/O — receiving and sending messages | while running | no |
| `127.0.0.1` (local voice-transcriber, faster-whisper) | voice transcription | only on voice messages | local — audio never leaves the host |
| `second_brain` (`localhost` MCP, Postgres + vault) | conversation memory & state | always | local — never leaves the host |

> [!IMPORTANT]
> Conversation memory and state live in the local `second_brain` (Postgres + vault) on the operator's host. The only data that leaves the machine is the prompt / response traffic to the configured AI providers — which is required for any LLM agent to function.

Secrets live in `channel.env` / `.claude/secrets` (`chmod 600`) and are never committed.

### PII masking (pii-proxy) — on by default

Every agent created from this repo talks to the model **only** through a local `pii-proxy` (`127.0.0.1:6300+`), which masks personal data through the host-wide `pseudonymizer` (`127.0.0.1:8300`). `install.sh` installs the pseudonymizer once per host; `new-agent.sh` installs one proxy per agent and writes `ANTHROPIC_BASE_URL` plus a second `SessionEnd` hook into the agent's `settings.json` (`orchestration/pii-setup.sh`). If the proxy's `/health` does not answer, the agent works **directly** (see below); a session that keeps getting 422/503 from the proxy raises a "stuck session" alert. The webhook-listener (`claude -p`) and multichat sessions read the same proxy URL from the agent's `settings.json`. CLI telemetry is switched off and transcripts are kept indefinitely (`cleanupPeriodDays` = 36500, owner decision: client context must survive).

Opt out explicitly with `SKIP_PII_PROXY=1` (loud warning; personal data then reaches the model provider unmasked). On the **Codex harness** there is no opt-out: the proxy forwards to `chatgpt.com`, its address is the `model_provider` in the agent's `config.toml`, and an agent without it is not installed (see [`docs/codex-harness.md`](docs/codex-harness.md#5-pii-masking-is-mandatory-at-install-time)). `install.sh` also warns, without blocking, when the host IP is outside Russia (152-FZ data localisation).

**When the proxy is down: the agent works directly** (owner decision, 23.11.2026; this replaces the old rule "no proxy — the agent does not start"). An agent must not go silent because its proxy fell over, so:

- `start-agent.sh` checks `/health` (and tries to start the proxy unit once). No answer — the agent starts **directly**: `claude` gets a copy of `settings.json` without `ANTHROPIC_BASE_URL` (plain `api.anthropic.com` with the subscription sign-in); Codex keeps its provider and only its address points straight at `chatgpt.com`.
- `watchdog.sh` checks the proxy every ~30 s. Three failures in a row → direct mode, two successes in a row → back through the proxy; one slow answer changes nothing. Switching to direct does not wait: if a turn is running, it is interrupted (Escape for `claude`, `turn/interrupt` for Codex) — on a dead proxy it would fail anyway. `claude` is restarted with `--continue` (the conversation stays) and the watchdog re-sends the last incoming message itself; the Codex driver resumes the same thread and repeats the same turn input. The message is repeated only if the turn had not answered it (no `Stop` after its delivery) and at most once (`state/pii-replayed-inbound`); the user is never asked to resend. Switching back through the proxy never cuts a turn: `claude` only from a clean idle prompt, Codex between turns. Multichat sessions follow the same mode file: a session in the old mode is closed between turns and the next message brings it up in the right mode.
- The webhook-listener checks the proxy before each job; if it is down, the job still runs, directly.
- "Down" also covers "the proxy is alive but the pseudonymizer is not": the proxy's `/health` then answers 503 with `"pseudonymizer":"down"` (otherwise every model request would get a 503 and the agent would stall). The operator message and `/doctor` name the cause — the pseudonymization service.
- Going back through the proxy happens only through the watchdog's hysteresis: a restart (including one made to switch modes) does not move the agent back on a single good check at start, and the counters reset on every mode change and restart — a crash-looping proxy no longer restarts the agent every half minute.
- **The risk:** while the proxy is down, **personal data goes to the model without masking**. The owner accepts this.
- **How to notice:** the operator gets **one** Telegram message when the agent switches to direct mode and one when it is back through the proxy (the listener adds its own warning at most once an hour if it ran a job directly before the watchdog switched). `/doctor` shows a warning while the proxy is down. The current mode is in `~/.claude-lab/<agent>/.claude/state/pii-mode` (`proxy` / `direct`).

**Already installed agents** (no re-install needed): `bash orchestration/pii-setup.sh host`, then `CLAUDE_LAB=~/.claude-lab bash orchestration/pii-setup.sh agent <id>`, then restart the agent unit (`claude-agent-<id>`); `claude` reads `settings.json` only at start.

**Masking library (`vendor/labops-pii`).** The pseudonymization service (`python -m labops_pii`, port 8300) and the media-masker (`python -m labops_pii.media.mask`, port 8320) are the shared `labops-pii` library, vendored at the repo root (`vendor/labops-pii/`, v1.1.4); the repo has no copies of its own. Since labops-pii 1.0.0 there are no profiles (`LABOPS_PII_PROFILE` is a startup error): the pseudonymizer unit enables the routes pii-proxy needs explicitly (`PSEUDONYMIZER_ENABLE_DELETE_THREADS`, `PSEUDONYMIZER_ENABLE_EXPOSE_BOOT_ID`, `PSEUDONYMIZER_ENABLE_CASE_LABELS`), the env file can override them. `pii-setup.sh host` copies it to `~/labops-pii-runtime/labops-pii`, builds one venv there from `pii-proxy/deploy/labops-pii.requirements.txt` (pinned by `labops-pii.constraints.txt`) and renders the unit templates from `pii-proxy/deploy/`. Addresses (`ADDRESS`) are masked (`PSEUDONYMIZER_ADDRESS_MASK=true`; `pii-setup.sh` adds it to existing env files only if the key is absent, so an operator override survives). Never edit `vendor/labops-pii` by hand: `python3 scripts/labops_pii_vendor.test.py` (part of `test.sh`) compares sha256 with `vendor/labops-pii/VERSION`.

**Updating the library:** fix it in the `labops-pii` repo (PR to `prod`, new tag), then in this repo run `labops-pii/tools/vendor.sh <path to this monorepo> <new tag> service,media`, diff `labops-pii.requirements.txt` against the library's `pyproject.toml`, run `bash test.sh` and `bun test` in `pii-proxy/`, and open a PR. On the host: `bash orchestration/pii-setup.sh host` (refreshes the copy and dependencies) and restart `labops-pseudonymizer` / `labops-media-masker` (`systemctl --user restart`).

---

## Part of labops

| Component | Layer | Provides |
|---|---|---|
| **agent-architecture** (this one · bundled component, this monorepo) | runtime / lifecycle | workspaces, memory, watchdog/systemd, hooks, swarm automation, `create-agent` |
| **[tg-plugin](../tg-plugin)** (bundled component, this monorepo) | channel | per-agent Telegram bot, voice, reactions, webhook `:6000+`, channel MCP tools (`reply`/`react`/…) |
| **[labops-second-brain](https://github.com/dediukhinpa/labops-second-brain)** (external repo) | memory | Postgres+pgvector, MCP `memory:5001` / `memory_router:5002` / `agent_router:5000` / `task:5003`, RBAC by Bearer |

---

## License

Proprietary — © 2026 LabOps.ai. All rights reserved. See [LICENSE](./LICENSE).
