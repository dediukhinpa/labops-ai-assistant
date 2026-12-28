# Running the swarm on Codex (ChatGPT subscription)

[Русская версия](codex-harness.ru.md)

The **harness** is the program the agents live in. LabOps supports two:

| Harness | What the agent runs on | Paid from |
|---|---|---|
| `claude` (default) | Claude Code | your Claude subscription (Max/Pro) |
| `codex` | Codex CLI | your ChatGPT subscription |

Everything else stays the same: the workspace and its memory, the shared second-brain,
the Telegram bot, the watchdog under systemd, the task board, PII masking.

This page explains, in plain words, what changes when you pick `codex`.

---

## 1. One harness for the whole swarm

- The harness is the **first question of the installer**:
  `Harness for the swarm (claude / codex) [claude]`.
  To answer it without a prompt, set `HARNESS=claude` or `HARNESS=codex`
  (`HARNESS=codex bash install.sh`). With `NONINTERACTIVE=1` and no `HARNESS`, the answer is
  `claude`.
- The choice is written to `~/.claude-lab/shared/swarm.env` (`HARNESS=codex`, mode `600`). Every
  script reads it from there. No file, or no `HARNESS` line, means `claude` — swarms installed
  before this option keep working without migration.
- **All agents use the same harness.** A mixed swarm is not supported. New agents
  (`create-agent` / `new-agent.sh`) inherit the harness and never ask about it.
- **You cannot switch the harness of an existing swarm with the installer.** If agents already
  exist and you re-run `install.sh` with the other harness, it stops with an explanation.

## 2. What the installer does on `codex`

1. **Checks the network**: `github.com` (the Codex package), `chatgpt.com` (where the agent's
   model traffic goes) and `auth.openai.com` (sign-in) must be reachable.
2. **Installs Codex CLI, pinned to version `0.171.0`.** It downloads the official release
   package from `github.com/openai/codex/releases`, checks its sha256 and unpacks it into
   `~/.local/share/labops-codex/0.171.0/` of the agents' user, with a link
   `~/.local/bin/codex`. Node.js is not needed. Nothing is put into `/usr/local/bin`.
   Older versions are kept, because running agents may still use them.
   The version is pinned because the Telegram driver relies on the `codex app-server`
   protocol of exactly this version; a newer Codex is adopted only together with a driver
   check and new checksums. Supported: Linux x86_64 and aarch64.
3. **Sets up PII masking — mandatory on Codex.** On a Codex swarm `SKIP_PII_PROXY=1` is
   refused, and if the masking service cannot be installed the installer stops. See section 5.
4. **Signs the swarm in to ChatGPT** (section 3).
5. **Asks for the model.** You can give a line alias — **`astra`** (most capable, complex
   coding), **`sol`** (fast go-to, the default) or **`terra`** (vision / computer use) — which
   is resolved to the latest slug of that line (`astra`→`gpt-6.2-astra`, `sol`→`gpt-6.2-sol`,
   `terra`→`gpt-6.1-terra`), or a full slug to pin a version. The resolved model is written to
   the agent's `config.toml` (`model = ...`). Model settings belong to the operator — do not
   change them without the owner.
6. Installs the Telegram channel (`tg-plugin`) **without** Claude Code and without Claude Code
   hooks — they are not needed on Codex.
7. Creates the first agent (Developer), as on Claude.

`bash install.sh --no-agent` prepares the machine — including the host PII-masking service and the
shared sign-in directory `~/.claude-lab/shared/codex` (mode 700) — and prints the sign-in command and
the `new-agent.sh` command instead of creating the agent. Re-running the installer as root (including
with `NONINTERACTIVE=1`) finds the harness already chosen in the agent user's swarm (`AGENT_OS_USER`
names that user explicitly) and does not replace it with the `claude` default.

## 3. Signing in: one ChatGPT login for the whole swarm

All agents share **one** sign-in. It lives in a shared folder:

```bash
CODEX_HOME=~/.claude-lab/shared/codex codex login --device-auth
```

The installer runs this for you (press Enter at the prompt). Codex prints a link and a code.
Open the link on any device (phone or laptop — no browser is needed on the server), sign in to
the ChatGPT account whose subscription the swarm should use, and enter the code.

- To sign in later, type `s` at the prompt or run the installer with `SKIP_CODEX_LOGIN=1`. The
  agent is still created but will not answer until you run the command above. You do not need
  to restart anything afterwards: the watchdog notices the sign-in and brings the agent up.
- Only a **ChatGPT subscription** sign-in is accepted. A Codex signed in with an OpenAI API key
  is treated as "not signed in" (that would be billed outside the subscription).
- Each agent has its own `CODEX_HOME` = `~/.claude-lab/<agent>/.codex/`. In it, `auth.json`,
  `auth.json.lock` and `auth.lock` are **links** to the shared folder. When any agent refreshes
  the token, the new token is written through the link, so every other agent sees it; the shared
  lock files stop two agents from refreshing at the same time. Separate copies would break each
  other on every refresh — that is why the sign-in is shared.
- If an agent already had its own `auth.json`, it is moved into the shared folder (when the
  shared one does not exist yet) or set aside as `auth.json.bak-<time>`.

Check the sign-in at any time:

```bash
CODEX_HOME=~/.claude-lab/shared/codex ~/.local/bin/codex login status   # "Logged in using ChatGPT"
```

## 4. Agent files on Codex

| Path | What it is |
|---|---|
| `~/.claude-lab/<agent>/.claude/` | the agent's workspace, same as on Claude: memory, hooks, scripts, secrets, the channel plugin |
| `~/.claude-lab/<agent>/.claude/AGENTS.md` | the agent's identity for Codex. Built from `AGENTS.src.md` (the same texts as `CLAUDE.md`, with a Codex version of the channel section). Codex cannot `@import` files, so the driver rebuilds `AGENTS.md` before every new thread — memory in it is always fresh. Edit the source and memory files, not `AGENTS.md` |
| `~/.claude-lab/<agent>/.codex/` | `CODEX_HOME` of the agent (mode `700`): `config.toml`, global rules `AGENTS.md`, `rules/`, Codex threads, links to the shared sign-in |
| `~/.claude-lab/shared/codex/` | the shared ChatGPT sign-in of the swarm (mode `700`) |
| `~/.claude-lab/shared/swarm.env` | `HARNESS=codex` |

`config.toml` (mode `600`) holds:

- `model` — the model (default `gpt-6.2-sol`);
- `model_reasoning_effort = "medium"` — the reasoning level of new threads;
- `model_provider = "labops-pii"` — **all model requests go through the agent's local
  pii-proxy** (`http://127.0.0.1:<port>/backend-api/codex`), signed in via ChatGPT;
- `approval_policy = "never"` and `sandbox_mode = "danger-full-access"` — the Codex equivalent
  of `--dangerously-skip-permissions` (see [SECURITY.md](../SECURITY.md));
- request compression turned off — the proxy must be able to read the request to mask it;
- the second-brain MCP servers. Their Bearer is read from the `AGENT_BEARER` environment
  variable (from the agent's `agent.env`); the token itself is not written into this file.

### Bringing template changes to existing agents

An update does **not** rebuild an existing `AGENTS.src.md` and does not overwrite an existing
`config.toml`: the installer only creates missing files. Both are changed by hand, as the agents'
user.

**Channel section.** `ARCH` is the updated `agent-architecture` directory (checkout or the
runtime copy). Take `codex_workspace.py` from there: the copy in the agent's `scripts/` may be old.

```bash
ARCH=/opt/labops/ai-assistant/agent-architecture
ID=<agent>
cd ~/.claude-lab/"$ID"/.claude
cp -p AGENTS.src.md AGENTS.src.md.bak-"$(date +%Y%m%d-%H%M%S)"
python3 -I "$ARCH/agent-template/codex_workspace.py" identity --agent-id "$ID" \
  --channel-section "$ARCH/agent-template/templates/codex/channel-section.md" \
  --channel-span 2 AGENTS.src.md AGENTS.src.md
```

Only the channel section (with the web search section) is replaced; running it again changes
nothing. Then restart the agent: the driver assembles `AGENTS.md` itself on start.

**Plan tool (`update_plan`).** Codex 0.171 has it off by default. Back up
`~/.claude-lab/<agent>/.codex/config.toml`, append these lines at the end of the file (skip if
the table is already there) and restart the agent:

```toml
[tools.update_plan]
enabled = true
```

After the restart the conversation continues in the same thread: Codex appends the new text to it.
If the instructions changed, the driver moves to a new thread at the next quiet moment and hands
the open work over (section 6). If only `core/passive/decisions.md` or `preferences.md` changed,
the thread stays the same.

**Reasoning level (`model_reasoning_effort`).** The update does not rewrite `config.toml`. Back it
up and add `model_reasoning_effort = "medium"` at the top level, right after `model` (before the
first `[...]` table, not at the end of the file). Whether to apply it to agents on other models is
the operator's decision.

The line affects **new threads only**: the current thread keeps its previous level. To change it
too, stop the agent and send app-server (with the agent's `CODEX_HOME`) one `thread/resume`
request with the `threadId` from `codex-thread.json` in the channel state directory and
`config: {"model_reasoning_effort": "medium"}`. It does not start a turn. Run app-server as the agent's
user and send `initialize` and `initialized` first, as for any client. Then start the agent.

## 5. PII masking is mandatory at install time

On Claude the pii-proxy is on by default but can be turned off. On Codex it cannot:

- the installer and `new-agent.sh` refuse `SKIP_PII_PROXY=1`;
- the agent's proxy is set up **before** its workspace is rendered, because the proxy address
  goes into `config.toml`; if the proxy cannot be set up, the agent is not created;
- `config.toml` has no route to the model other than the proxy.

### When the proxy is down: the agent works directly (owner decision, 23.11.2026)

If the agent's pii-proxy stops answering, the agent **keeps working without it** instead of
going silent. While that lasts, **personal data goes to the model unmasked** — the owner accepts
this risk. How it works:

- the watchdog checks the proxy's `/health` every ~30 s. Three failures in a row switch the
  agent to *direct* mode, two successes in a row switch it back (one slow answer changes
  nothing). It also tries to start the proxy unit itself;
- switching to direct does not wait for the turn: the driver interrupts it (`turn/interrupt`;
  on a dead proxy it would fail anyway), restarts `codex app-server`, continues the **same
  thread** (`thread/resume`), so the conversation is kept, and repeats the same turn input. A
  turn that finished on its own before the interrupt is not repeated; a turn that already
  failed on the dead proxy is repeated without an error message to the user. Switching back
  through the proxy happens only between turns. In direct mode only the provider's address changes
  (`-c model_providers.labops-pii.base_url="https://chatgpt.com/backend-api/codex"`, the same
  backend the proxy forwards to, the same ChatGPT sign-in). The provider itself is not
  switched: Codex refuses to resume a thread with a different provider;
- an agent that starts while the proxy is down starts in direct mode right away;
- the current mode is in `~/.claude-lab/<agent>/.claude/state/pii-mode` (`proxy` or `direct`).

How to notice: Telegram gets **one** message when the agent switches to direct mode ("pii-proxy
is down — working directly, personal data is not masked") and one when it is back through the
proxy. `/doctor` shows the same warning while the proxy is down.

On Codex the proxy forwards to `https://chatgpt.com`, masks the OpenAI Responses requests
Codex sends and restores the values in the streamed answer. Details:
[`pii-proxy/README.md`](../../pii-proxy/README.md).

### Web search goes around the proxy

Codex has its own web search, so agents on Codex need no separate search skill. That search
runs inside chatgpt.com (`codex_apps`), **not through pii-proxy**: a query leaves exactly as the
model wrote it. The owner decided on 23.11.2026 to keep search on and accept this. As a safeguard,
the agent's instructions (`AGENTS.md`) forbid putting personal data from the conversation into a
search query. To switch search off for one agent, add `web_search = "disabled"` and, under `[features]`,
`apps = false` to its `.codex/config.toml` (the search tool comes from the apps feature) and
restart the agent.

## 6. How the agent runs: the driver

On Claude, the watchdog starts the Claude Code terminal app in tmux and the Telegram plugin
lives inside it. On Codex there is no terminal app to type into. Instead:

```
systemd → watchdog.sh → start-agent.sh → tmux session labops-<agent>
                                            └─ driver: the tg-plugin process (bun, LABOPS_HARNESS=codex)
                                                 └─ codex app-server (JSON-RPC over stdio)
```

- The **driver** is the same `tg-plugin` process in Codex mode. It is the agent's main process:
  it reads Telegram, starts `codex app-server` as its child and talks to it over JSON-RPC.
  tmux only hosts the process — nothing is typed into a screen and nothing is parsed from one,
  so there is no "stuck input" class of problems. `tmux attach -t '=labops-<agent>'` shows its
  log.
- The channel tools (`reply`, reactions, sending files, downloading attachments, …) are given
  to Codex over MCP on the plugin's internal port (`127.0.0.1:6000+`, path `/mcp`), protected by
  a random token that changes on every start.
- **One long-lived thread.** The driver keeps one Codex thread for the agent, like one long
  Claude session. Its id is saved; after a restart the driver resumes the same thread, and only
  if that fails starts a new one, with the last messages of the old one.
- **Handover when the thread changes.** The thread changes after 60 turns or a 6 MB log
  (`LABOPS_CODEX_ROTATE_TURNS`, `LABOPS_CODEX_ROTATE_BYTES`, 0 turns it off), when the
  instructions change, and on `/reset`. Before that the agent writes a summary in a hidden turn:
  unfinished work, promises, decisions, drafts, what it expects from the person. The new thread
  gets all of it plus the last messages; a copy is kept in `codex-handoff.json` next to
  `codex-thread.json`. The change waits until the person answers the agent's question and gives
  way to new messages. If the summary fails, the thread stays and the driver tries again 5 turns
  later. At twice the limit the change is no longer postponed, and after three failed summaries
  in a row it goes ahead without one: the operator gets one warning.
- **After compaction** the driver puts back the diary entries the thread has not seen yet.
- **Second-brain unavailable.** Codex does not reconnect a memory server that was down when the
  thread started. The driver reconnects it between turns and tells the agent that shared memory
  is missing. If memory already worked during this run, the operator gets one plain-language
  message after two failed attempts. Memory without a key (`AGENT_BEARER` unset or rejected) and
  memory that has been down since startup are only logged.
- **One queue for all input.** Telegram messages, tasks from the task board / agent router and
  webhook deliveries all go into the same queue. If the agent is idle, a message starts a new
  turn. If a turn is running and the message comes from the same chat, it is added to the
  running turn (like a person adding a line to an active conversation); a message from another
  chat waits for the turn to end. Tasks from the board arrive as files in
  `state/codex-inbox/` of the workspace; a file is deleted only after the driver accepted it,
  so a crash means a repeat, not a lost task.
- **Reactions and progress.** 👀 when the message is taken into work, 👌 when the turn ends.
  The live progress status in Telegram is built from app-server events, by the same code as on
  Claude.
- **The answer.** The agent's final message of the turn is sent to the chat that started the
  turn automatically — the agent does not have to call `reply`. `reply` is used for progress
  notes and files; text already sent with `reply` is not repeated. If the turn fails, the chat
  gets a short warning with the error.
- **Failed turns.** The driver retries a transient failure (network, overload, a brief 429) after
  15 and 60 seconds. A turn that has already done something is never replayed with the original
  text: the agent is told to continue from where it stopped. If the outcome of the last action is
  unknown, the driver asks the operator and moves a board task file to `state/codex-inbox/failed/`.
- **Queue.** Board tasks and webhooks run as separate turns and never join the operator's
  conversation. `/stop` interrupts the turn and drops the chat's waiting messages and the pending
  retry; board tasks that have not started stay queued.
- **Questions.** The agent asks in a plain message — never as buttons or a menu: choices are
  listed in words, one question at a time, and it waits for the reply. The operator answers
  with an ordinary message. If Codex calls its question tool anyway, the driver sends the
  question as plain text too.
  Approval requests are not expected (`approval_policy = never`); if one comes, the driver
  declines it and logs it.
- **Memory hooks.** On Claude the hooks are called by Claude Code; on Codex the driver calls
  the **same scripts**: `session-start` (fresh memory into the first turn of a new thread),
  `stop` (after each turn), `precompact`, `heartbeat` (on events and once a minute when idle)
  and `brain-flush` (when the driver stops and before `/reset`). On a restart the driver gets up
  to ~30 s to save memory to the second-brain before it is stopped.
- Telegram, webhook, voice and support tokens are removed from the environment Codex gets, so
  commands the model runs cannot read them.
- Per-person sessions (`multichat`) are not available on Codex yet — the agent runs one
  session.

### Watchdog on Codex

The watchdog does not look at a screen. It checks:

- the driver process is alive and its port `6000+` listens (three misses in a row → restart);
- the heartbeat is fresh (older than 5 minutes → the driver hung → restart);
- the agent has been idle for 10 minutes (`MEMORY_IDLE_CONSOLIDATE_MIN`) → asks it once per idle
  period to process its diary, as on Claude; nothing is posted to the chat;
- the swarm is signed in to ChatGPT. If not, the operator gets **one** alert with the sign-in
  command and the watchdog waits instead of restarting in a loop; when the sign-in is back,
  the agent is restarted automatically;
- the pii-proxy answers `/health`. If not, the agent is switched to direct mode (section 5).

## 7. `/reset` and `/doctor` on Codex

- **`/reset`** — starts the agent from a clean context, memory is kept. On Codex the
  plugin does it itself: it waits until the current turn ends, asks the agent for a summary of
  unfinished work, saves memory to the second-brain, rebuilds `AGENTS.md` and starts a new
  thread with that summary. No confirmation needed (`/reset force` is still accepted).
- **`/doctor`** — checks the agent and fixes what it can, as on Claude. On Codex it checks the
  ChatGPT sign-in, the systemd unit, the tmux session, the driver (process, port, heartbeat —
  restarts it if broken), the plumbing and the second-brain. If the plugin itself is down, the
  watchdog reads `/doctor` from Telegram directly.
- **`/stop`** — interrupts the current turn. An active goal is paused (section 8).

## 8. Goals: /goal

A goal is a task the agent keeps working on by itself, turn after turn, until it is done. A
normal message gives one turn and one answer. With a goal the next turn starts as soon as the
previous one ends, and you do not have to say "go on".

**Use it** for multi-step work with a checkable end: get the tests green, move every file to a new
format, work through a list of twenty items.

**Do not use it** for a short question (a normal message is enough); for ongoing monitoring
("watch the server"), which has no end and would only burn the limit; or for a task where nobody
can tell when it is finished ("make it better").

### Commands

| Command | What it does |
|---|---|
| `/goal text` | set a goal and start working (4000 characters at most) |
| `/goal` | goal state: status, tokens spent, budget, time |
| `/goal pause` | pause: no new turns start, the running one finishes |
| `/goal resume` | continue |
| `/goal clear` | drop the goal |

While a goal is unfinished a new one does not silently replace it: run `/goal clear` first. The
commands are accepted only in a private chat from an allowed user, like `/stop` and `/reset`.

An example of a good goal (what to do, how to check it, what to leave alone):

```
/goal Get the tests in services/billing green. Done when `pytest -q services/billing` passes
with no failures and no skips. Do not change the tests or the public functions.
At the end, tell me what was broken.
```

### While a goal is running

- **Your messages.** If a goal turn is running, a message from the chat that set the goal is added
  to it and the answer comes at the end of that turn. A message from another chat, or one sent
  between turns, gets a turn of its own. Then the goal goes on.
- **Board tasks** and tasks from other agents: the goal is held, the task runs as a separate turn,
  and after the queue is empty the goal continues by itself.
- **Intermediate steps are not sent.** You get the result, a question, or a message saying why
  the work stopped.
- **`/stop`** interrupts the turn and pauses the goal. Continue with `/goal resume`.
- **Complete** — one message with the result and the tokens spent.
- **Blocked** — the agent asks a question in text. Answer with a normal message in the same chat
  and the work continues.
- **A transient failure** of a turn is retried by the driver (after 15 and 60 seconds, at most
  twice in a row), then the goal is paused and you are told. If it is unknown whether the last
  action happened, there is no retry: the goal is paused and the agent asks you.
- **An agent restart, `/reset` and a thread change keep the goal**, along with the remaining
  budget. A paused goal stays paused after a restart. If the agent restarted in the middle of
  an action and it is unknown whether it finished, the goal is paused: check the result and send
  `/goal resume`.

The agent may also set a goal itself if you ask it to in a normal message; you get a message about it. Such a goal
never gets more than the normal budget.

### Budget and subscription limit

Every goal has a budget, **500,000 tokens** by default (uncached input plus output). That is
roughly 20–35 ordinary turns. When the budget runs out the goal is paused and you get one
message; `/goal resume` grants another portion of the same size.

The ChatGPT subscription limit is **shared by the whole swarm**: a long goal of one agent spends
everyone's allowance. When the limit is hit the goal is paused and **does not resume by itself**,
even after the limit resets: send `/goal resume`.

To change the budget size, set `LABOPS_CODEX_GOAL_BUDGET` (a whole number of tokens) in the
agent's `channel.env` — `/etc/labops-plugin/<agent>/channel.env`, or, if that does not exist,
`~/.claude-lab/shared/state/<agent>/telegram/channel.env`. Restart the agent after editing. On a
plan with a small limit, lower the value.

### On Claude

`/goal` from Telegram does not work on the `claude` harness: Claude Code commands are parsed only
by its own interface, while the chat delivers plain text. Describe the task in a normal message.

## 9. Tasks from other agents (webhook-listener)

The `webhook-listener` runs one-off agent-to-agent jobs. In a Codex swarm it runs
**`codex exec` instead of `claude -p`** — in the agent's workspace, with the agent's
`CODEX_HOME`, so the job uses the same model, the same pii-proxy and the same second-brain
access as the agent. If the proxy does not answer, the job still runs, directly (same
`base_url` override as the driver), and the owner gets a warning at most once an hour. `codex exec` with a ChatGPT sign-in is an officially supported way to use
the subscription, so it is allowed; the ban on headless `claude -p` stays for Claude.

## 10. Troubleshooting

| Symptom | What to do |
|---|---|
| Telegram alert "Codex is not signed in to ChatGPT" | `CODEX_HOME=~/.claude-lab/shared/codex codex login --device-auth` — once for the whole swarm; agents come up by themselves |
| Message "pii-proxy is down — working directly" | the agent works, but personal data is not masked. Check `systemctl --user status labops-pii-proxy@<agent>`; when the proxy is back the agent returns to it by itself and says so |
| The agent is silent, no alert | send `/doctor`; or `tmux attach -t '=labops-<agent>'` to read the driver log |
| Wrong Codex version | `~/.local/bin/codex --version` must print `0.171.0`; re-run `install.sh` to put it back |
| Want to switch the swarm between Claude and Codex | not done by the installer; it is a separate procedure agreed with the owner |
