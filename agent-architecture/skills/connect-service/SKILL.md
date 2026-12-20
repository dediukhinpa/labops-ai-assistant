---
name: connect-service
description: Use when a person asks to connect an external service to the agent - calendar, mail, notes, chat, tasks, files, CRM - for example "подключи календарь", "подключи Notion", "подключи почту Gmail", "добавь мой Google Drive", "connect my calendar", "connect Notion", "link my Gmail", "hook up Slack". Finds the service, gets a connection link for the person, waits for the connection in a separate process and reports the result in the same chat. Never use it to disconnect or reconnect a working connection.
---

# Connecting an external service by link

The person clicks one link in the browser; the service is then connected to their account and
the agent can use it. The script `scripts/connect_service.py` finds the service, gets the
link and starts a separate watcher (up to 30 minutes), which reports back to this chat when the
connection appears. Output of every command is one JSON object. The script works the same
on both harnesses (Claude Code and Codex); it reads the harness itself.

Run it from the skill directory (`python3 scripts/connect_service.py ...`).

## Order of work

1. **Search.** `find "<product name in English>"`, and if it says `not_found`, once more with
   the Russian name. Never say "I can't" before you have searched.
2. **Read the status.**
   - `connected` -> already connected: do not send a link, make ONE safe read-only call to the
     service and tell the person what you see.
   - `found` -> `link "<name>" --chat-id <chat_id from the message>`.
   - `similar` -> do NOT present it as the requested service. Name the options in words with
     the developer and ask which one is meant. No menus, no buttons.
   - `not_found` -> say plainly that this service cannot be connected this way. Do not suggest
     registering a developer app, API keys or passwords. For Claude the output contains a hint:
     if you can find the official MCP address on the service's own site, repeat with `--url`.
3. **Handle the `link` status.**
   - `pending` -> send the link (below). If `watching` is false, no result will arrive by
     itself (waiting could not be started): tell the person to write when they have clicked,
     then check with `status`.
   - `connected` -> already connected: no link, make the read-only call (see above).
   - `similar` / `not_found` -> as in step 2.
   - `unavailable` -> say plainly that this service cannot be connected right now; no link.
   - `error` (or a failed command) -> one short honest message, offer to try again later; no
     technical details.
   Send the link as ONE short message in the person's language: what is being connected and
   the link. The link is plain text, the whole address on its own line, no formatting, never
   shortened. Do not ask them to write "done".
   - If `shared_login` is true, say in the same message that the other agents will get access
     to this service too, and that they will see the new tools after their own restart.
   - Claude: send it with one `reply` call. Codex: the message IS the final message of the
     turn; do not call `reply` (it would be delivered twice).
4. **End the turn.** Do not wait and do not poll yourself; the watcher does it. The result
   arrives in this chat as a new message from the connect service (also when the link was
   asked for from two chats: each chat gets it):
   - connected: make ONE safe read-only call, check that it answers, write one short message
     "connected" with what you see (no excess content); if it failed, say so honestly. If the
     message says only part of the service is connected and another link is needed, say that
     and offer to send the next link (run `link` again);
   - timeout / error: one short honest message, offer to send the link again; do not poll.

A second `link` for the same service while the watcher runs returns the same link with
`watching: true`; there is never more than one watcher per service.

## Rules

- Never disconnect, log out of, or reconnect a connection that works.
- Never send the person to a terminal, settings or menus; the link is the whole instruction.
- Passwords and keys: never ask for them in chat. If the service asks for an app password
  (iCloud may), the person types it only on the service's own connection page.
- `status "<name>"` tells whether it is connected now (use it when the person writes after the
  agent was restarted: a restart ends the waiting).

## Honest limits

- The browser may ask the person to sign in to ChatGPT / claude.ai with the same account.
- Not verified: the page that iCloud shows during connection (it may ask for an app password).
- The link only starts the connection: it is confirmed by the watcher, not by the click.
- Restarting the agent while waiting ends the waiting; on the person's next message use
  `status`.
