// Inbound message handlers for Telegram.
//
// T4 scope: each handler extracts the gate inputs from a grammY Context,
// calls gateTelegramMessage, and on allow forwards a minimal placeholder
// notification through the MCP channel. Drops log at debug only.
//
// T7 added reply-context wrapping via prompt/build.ts (untrusted_metadata
// for reply bodies). T8 adds media descriptors: each media handler now
// builds a typed MediaDescriptor, renders it via renderMediaDescriptor,
// and passes the result through buildChannelContent so the prompt the
// agent sees has `<media kind="..." .../>` tags above the user text.
//
// Photo handler additionally downloads the photo after the allowlist gate
// passes (mirrors gateway.py:863-901 + server.ts:791-815). Voice handler
// optionally calls the local voice-transcriber via maybeTranscribeVoice — failure does
// not crash, the descriptor records transcription_status=failed/unavailable.
import type { Context } from 'grammy'
import type { Server } from '@modelcontextprotocol/sdk/server/index.js'

import type { AppConfig, StatePaths } from '../config.js'
import type { Logger } from '../log.js'
import type { TelegramApi } from '../channel/tools.js'
import type { StatusManager } from '../status/status-manager.js'
import type { MultichatPolicy } from '../chats/policy-loader.js'
import type { MultichatRouter } from '../router/multichat-router.js'
import type { InboundMessage } from '../router/inbox-bridge.js'
import { inboundSinkActive, sendChannelNotification, type ChannelEvent } from '../channel/notify.js'
import {
  checkDmRouterAccess,
  shouldRouteDmPerPerson,
} from './dm-routing.js'
import { ensureSubmitted, resolveAgentSession } from '../channel/ensure-submit.js'
import type { ChoiceDialogRelay } from '../channel/choice-dialog.js'
import type { ElicitationRelay } from '../channel/elicitation.js'
import { recordInboundDelivery } from '../channel/inbound-marker.js'
import type { ClientRelay } from './client-relay.js'
import { gateTelegramMessage, type GateInput } from './gate.js'
import { isAddressedToBot } from './addressing.js'
import { messageText } from './rich-message.js'
import {
  buildChannelContent,
  type BotIdentity,
  type TelegramReplyMessage,
} from '../prompt/build.js'
import {
  downloadPhotoToInbox,
  maybeTranscribeVoice,
  renderMediaDescriptor,
  type BotApiForDownload,
  type MediaDescriptor,
} from './media.js'
import type { LocalApiConfig } from './local-api.js'
import {
  executeOobResult,
  handleOobCommand,
  parseOobCommand,
  resolveDoctorRequestPath,
  resolveResetRequestPath,
  type OobContext,
} from '../commands/oob.js'
import {
  isPermissionApprover,
  parsePermissionTextReply,
  type PermissionRelayHooks,
} from '../channel/permissions.js'
import type { AskUserQuestionUi } from './ask-user-question.js'
import type { MediaConsent } from '../channel/media-consent.js'
import { AlbumBuffer, type Album } from './album-buffer.js'
import {
  compositeAlbumKey,
  dropAlbumDir,
  moveToAlbumDeadLetter,
  persistFragment,
  type PersistedAlbumMeta,
} from './album-persistence.js'
import type { InboundWatcher } from './watcher.js'
import { ackTaken } from './ack-taken.js'

// Fire-and-forget: after an inbound is delivered via the channel notification,
// make sure Claude Code actually submitted it. The research-preview channel
// auto-submit intermittently leaves the message stuck in the input; this
// re-submits the ORIGINAL text via the agent's tmux session when that happens.
// Off unless we can resolve our own session (AGENT_ID) and not opted out.
// Never awaited and never throws — delivery must not depend on it.
export function scheduleEnsureSubmit(content: string, log: Logger): void {
  // Драйвер Codex принимает сообщение сам (app-server отвечает на turn/start): поля ввода
  // tmux, которое нужно досылать, и меток доставки для watchdog у него нет.
  if (inboundSinkActive()) return
  // Метку пишем ДО любых ранних выходов: watchdog решает по ней, можно ли
  // досылать нарисованное в поле, и это решение не должно зависеть от того,
  // включена ли досылка на стороне плагина.
  recordInboundDelivery(content, log)
  if (process.env.TELEGRAM_ENSURE_SUBMIT === '0') return
  const session = resolveAgentSession()
  if (session.length === 0) return
  void ensureSubmitted({ session, content, log }).catch((err: unknown) => {
    log.debug('ensure-submit: unexpected rejection (ignored)', {
      error: err instanceof Error ? err.message : String(err),
    })
  })
}

// A single buffered album item — one Telegram update that belongs to an
// album. We capture everything needed to emit a combined channel notification
// without re-parsing the original ctx (which is short-lived per update).
export interface AlbumEntry {
  /** Pre-rendered `<media .../>` descriptor strings for this item. */
  descriptors: string[]
  /** Local filesystem paths for downloaded media in this item (router path).
   *  Empty when no media in this item was downloaded inline (only `photo`
   *  triggers an immediate download today). */
  mediaPaths: string[]
  /** Trimmed caption text for this item ('' when no caption). */
  caption: string
  /** Per-item message_id — used to surface first message_id in meta. */
  messageId: number | undefined
  /** Reply context, if this item was a reply. First non-null wins on flush. */
  reply: TelegramReplyMessage | undefined
  /** FIX-D B1 (2026-05-27): whether `isAddressedToBot` returned true for
   *  THIS fragment at push time. Telegram only carries the caption/@mention
   *  on one fragment of an album — sibling fragments arrive bare. We must
   *  buffer them anyway and aggregate at flush: any fragment with
   *  `addressedAtPush=true` ⇒ the whole album is addressed. In DMs the
   *  flag is always true (private chat ⇒ addressed unconditionally).
   *  Optional for back-compat with disk-recovered entries written by
   *  pre-FIX-D versions; the album dispatch treats `undefined` as true
   *  (those builds dropped unaddressed fragments at the gate, so anything
   *  on disk was addressed at the time). */
  addressedAtPush?: boolean
}

// Album-level dispatch deps. Subset of HandlerDeps used by sendAlbumNotification.
export interface AlbumDispatchDeps {
  server: Server
  config: AppConfig
  log: Logger
  bot: BotIdentity
  telegramApi: TelegramApi
  statusManager?: StatusManager
  // Multichat router + policy. When both present, album flushes are
  // dispatched as a single InboundMessage (captions merged, media_paths
  // concatenated). Otherwise the legacy MCP notify path runs.
  router?: MultichatRouter
  policy?: MultichatPolicy
}

export interface HandlerDeps {
  server: Server
  config: AppConfig
  statePaths: StatePaths
  telegramApi: TelegramApi
  log: Logger
  // BotIdentity is shared by reference from server.ts — its id/username are
  // populated by grammy's onStart callback before any update reaches us.
  bot: BotIdentity
  // Bot.api passthrough for photo download (getFile). Kept narrow so the
  // handler module never reaches into grammY internals.
  botApi: BotApiForDownload
  // Telegram bot token, used to build file-CDN URLs. Redacted in logs by
  // config.redactToken before any error escapes the process.
  botToken: string
  // Локальный Bot API (TELEGRAM_API_ROOT); не задан -- облако, как раньше.
  localApi?: LocalApiConfig
  // Minimal env subset — address and token of the local voice transcriber.
  env: { VOICE_TRANSCRIBER_URL?: string; VOICE_TRANSCRIBER_TOKEN?: string }
  // Permission relay hooks — when present, the text handler intercepts
  // "yes <id>" / "no <id>" replies from approvers and emits verdicts.
  // Optional so older tests that don't exercise permissions still compile.
  permissionHooks?: PermissionRelayHooks
  // Окно выбора Claude Code, отправленное оператору: ответ цифрой выбирает пункт
  // и агенту не доставляется (choice-dialog.ts). Нет — ветка пропускается.
  choiceDialog?: ChoiceDialogRelay
  /** Релей запросов MCP elicitation: ответ человека текстом (оба харнеса). */
  elicitation?: ElicitationRelay
  // T11: status manager owns the "Печатает.../🔧 tool" transient. Optional
  // so older T4-T10 tests that pre-date T11 still compile against this
  // type — when absent we just skip status creation.
  statusManager?: StatusManager
  // T9: album buffer collects per-mgid items and fires a flush callback
  // after `config.album.flush_ms` of silence. Optional so older T4-T8
  // tests still compile — when absent, every media message goes through
  // the single-media path (no album merging).
  albumBuffer?: AlbumBuffer<AlbumEntry>
  // PR-A3 (2026-05-20): InboundWatcher fires an auto-reply «<агент> занят»
  // when the operator sends plain text mid-tool. Optional so older tests
  // compile — when absent, the watcher branch is skipped and behaviour
  // matches the pre-A3 path. Insertion point in handleInboundText sits
  // AFTER OOB resolution and BEFORE gateAndNotify: OOB still wins, and
  // Claude still receives the channel notification regardless.
  watcher?: InboundWatcher
  // Multichat router. When present together with `policy`, all gated
  // inbound traffic is dispatched to the per-chat tmux session via
  // `router.dispatch(InboundMessage)` instead of the legacy
  // sendChannelNotification path. Absent in legacy single-chat
  // deployments — handlers fall back to the historical MCP notify path.
  router?: MultichatRouter
  // Multichat policy. Drives gate.ts group-chat allowlist, addressing
  // mention_allowlist, and per-chat behaviour. MUST be paired with
  // `router` to flip the dispatch path; passing one without the other
  // is a wiring bug at the server.ts level (Batch 5 enforces this).
  policy?: MultichatPolicy
  // PRX-1 TASK-2 (2026-05-27): AskUserQuestion Telegram UX. The text
  // handler consults `tryHandleOtherText` BEFORE the permission-reply
  // short-circuit so a follow-up «Другое» text answer never gets
  // mis-parsed as `yes <id>` / `no <id>`. Optional — when absent (old
  // wiring / tests that predate TASK-2), the consumption is skipped
  // and inbound text flows through the existing paths unchanged.
  askUserQuestionUi?: AskUserQuestionUi
  // Релей клиентов поддержки (client-relay.ts): приватные сообщения ПОСТОРОННИХ
  // user_id уходят на эндпоинт продукта, а не в агентскую логику. Не задан --
  // ветка выключена и посторонние молча дропаются гейтом, как раньше.
  clientRelay?: ClientRelay
  // Разрешение владельца на оригинал вложения: код-ответ владельца перехватывается до
  // любой другой логики и агенту не доставляется. Не задан -- функция выключена.
  mediaConsent?: MediaConsent
}

// Личка постороннего человека: не владелец из config и не пользователь из policy.
function isOutsiderDm(ctx: Context, deps: HandlerDeps): boolean {
  if (ctx.chat?.type !== 'private') return false
  const from = ctx.from
  if (from === undefined || from.is_bot) return false
  const id = String(from.id)
  // Outsider = anyone gateDm would drop. policy.allowlist.users is not checked:
  // it admits people to the group only, so a group member's DM used to skip the
  // relay and then be dropped by the DM gate -- silence instead of an answer.
  if (deps.config.allowed_user_ids.some(v => String(v) === id)) return false
  return true
}

// Coerce grammY's reply_to_message Message shape into the narrower
// TelegramReplyMessage that prompt/build.ts consumes. Only the fields the
// classifier uses are forwarded — full Message type carries dozens of
// service-message fields that the prompt builder ignores by design.
function adaptReply(
  reply: NonNullable<Context['message']>['reply_to_message'] | undefined,
): TelegramReplyMessage | undefined {
  if (!reply) return undefined
  const out: TelegramReplyMessage = {
    message_id: reply.message_id,
    date: reply.date,
  }
  if (reply.from) {
    out.from = {
      id: reply.from.id,
      is_bot: reply.from.is_bot,
      ...(reply.from.username !== undefined ? { username: reply.from.username } : {}),
    }
  }
  const replyText = messageText(reply)
  if (replyText !== undefined) out.text = replyText
  if (reply.caption !== undefined) out.caption = reply.caption
  return out
}

// PR-A3 — auto-reply gate. The InboundWatcher must never fire for
// senders/chats that aren't on the allowlist: a future group-chat use of
// the bot would otherwise leak bot activity to non-allowed senders. We
// mirror the OOB short-circuit's allowlist check (allowed_user_ids AND
// allowed_chat_ids — defence in depth even when the gate lets the message
// through). DM-only is NOT required here; auto-reply makes sense in any
// allowlisted chat. Returns true when the watcher is permitted to fire.
function watcherAllowed(
  ctx: Context,
  config: AppConfig,
  policy?: MultichatPolicy,
): boolean {
  const senderNum = ctx.from?.id
  const chatNum = ctx.chat?.id
  if (senderNum === undefined || chatNum === undefined) return false
  // Multichat: defer to policy.allowlist for both user and chat. Symmetric
  // with the gate's group branch — a sender allowed by policy in a
  // policy-listed chat may trigger the auto-reply even in a group.
  if (policy) {
    const userOk = policy.allowlist.users.includes(String(senderNum))
    const chatOk = policy.allowlist.chats.includes(String(chatNum))
    return userOk && chatOk
  }
  if (!config.allowed_user_ids.includes(senderNum)) return false
  // allowed_chat_ids may be a mix of strings and numbers — coerce both
  // sides to string for comparison, same as the OOB block does.
  const allowedChatSet = new Set(config.allowed_chat_ids.map((v) => String(v)))
  if (!allowedChatSet.has(String(chatNum))) return false
  return true
}

// Bug #3 (TASK-4, 2026-05-27) — addressed-only side effects.
//
// `watcherAllowed` checks who the sender/chat are, but in groups any
// allowed sender's message would trigger auto-reply and tmux-mirror
// bump even when the bot was not addressed. That leaks bot activity
// (typing bubble, status edits, mirror re-anchor) on every normal
// group message — the operator and other speakers would see the bot
// "react" to traffic that wasn't directed at it.
//
// Composite gate: allowlist-pass (chat/sender) AND addressing-pass
// (DM, or group with @mention / reply-to-bot). DMs pass addressing
// unconditionally because `isAddressedToBot` returns true for private
// chat regardless of mention_allowlist. We reuse the existing
// `isAddressedToBot` helper so addressing semantics stay in one place
// (DM vs group rules, mention_allowlist for groups) and side-effect
// triggers can never disagree with the reaction gate.
function isSideEffectAllowed(
  ctx: Context,
  config: AppConfig,
  policy?: MultichatPolicy,
): boolean {
  if (!watcherAllowed(ctx, config, policy)) return false
  // Addressing gate. mention_allowlist defends groups; DM passes through.
  return isAddressedToBot(ctx, policy?.mention_allowlist)
}

// Fire-and-forget watcher trigger. Encapsulates the allowlist gate +
// `void`/`.catch` boilerplate so every inbound handler (text + media) can
// invoke the watcher with one call. Optional `deps.watcher` makes this a
// no-op when the watcher isn't configured — older tests stay compatible.
//
// Bug #3 (TASK-4): use `isSideEffectAllowed` (allowlist AND addressing)
// so a non-addressed group message never triggers «<агент> занят».
function maybeTriggerWatcher(ctx: Context, deps: HandlerDeps): void {
  if (!deps.watcher) return
  if (!isSideEffectAllowed(ctx, deps.config, deps.policy)) return
  const chatNum = ctx.chat?.id
  const msgId = ctx.message?.message_id
  if (chatNum === undefined || msgId === undefined) return
  void deps.watcher
    .maybeAutoReply({ chatId: String(chatNum), messageId: msgId })
    .catch((err) => {
      deps.log.warn('watcher auto-reply error (ignored)', {
        chat_id: String(chatNum),
        error: err instanceof Error ? err.message : String(err),
      })
    })
}

// FIX-D M1 (2026-05-27): chat-type detection from a stringified Telegram
// chat id. Telegram uses negative ids for groups, supergroups, and
// channels; positive ids are user/bot DMs. We rely on this convention so
// the album-dispatch path can enforce the policy+router XOR check even
// when it only has `ids.chatId` to work with (the original ctx is gone
// by flush time). Defensively coerced — non-numeric ids return false.
function isGroupChatId(chatId: string): boolean {
  if (chatId === '') return false
  return chatId.startsWith('-')
}

// FIX-D M1 (2026-05-27): defence-in-depth wiring check.
//
// The server boots with `policy` and `router` together (or both absent).
// A wiring bug that supplies only one half would otherwise let group
// traffic past gate.ts (because the policy unlocks the group branch)
// and into `sendChannelNotification` (because no router exists), which
// leaks chat-specific traffic into the master legacy session.
//
// Returns true when the current dispatch is in the BAD half of the XOR
// AND the chat is non-private (DMs are unaffected — they use the legacy
// notify path even in multichat builds).
function isPolicyRouterMisconfig(
  hasPolicy: boolean,
  hasRouter: boolean,
  isGroup: boolean,
): boolean {
  if (!isGroup) return false
  // XOR: exactly one of policy/router is set.
  return (hasPolicy && !hasRouter) || (!hasPolicy && hasRouter)
}

// Extract the four fields the gate cares about from a grammY Context. Kept
// separate so unit tests for gate.ts don't need a real Context shape.
function gateInputFromContext(ctx: Context): GateInput {
  const chatType = ctx.chat?.type
  const chatId = ctx.chat?.id !== undefined ? String(ctx.chat.id) : undefined
  const senderId = ctx.from?.id !== undefined ? String(ctx.from.id) : undefined
  const isBot = ctx.from?.is_bot
  return {
    // grammY's chat.type is a wider union (incl. 'channel') — we narrow here.
    chatType: chatType as GateInput['chatType'],
    chatId,
    senderId,
    isBot,
  }
}

// Shared metadata layout. Identifier-style keys only — notify.normalizeMeta
// will silently drop hyphens, but we never emit them in the first place.
function buildMeta(
  decision: { kind: 'allow'; senderId: string; chatId: string },
  ctx: Context,
): Record<string, string> {
  const meta: Record<string, string> = {
    source: 'telegram',
    chat_id: decision.chatId,
    user_id: decision.senderId,
    ts: new Date().toISOString(),
  }
  if (ctx.message?.message_id !== undefined) {
    meta.message_id = String(ctx.message.message_id)
  }
  return meta
}

// Common gate+notify body. Each per-kind handler computes its primary text
// and (in T8+) a list of MediaDescriptors via buildMedia. We render the
// descriptors and feed them to buildChannelContent so the agent sees
// `<media .../>` tags above the user's text and reply block.
async function gateAndNotify(
  ctx: Context,
  deps: HandlerDeps,
  buildText: () => string,
  buildMedia: (() => Promise<MediaDescriptor[]>) | undefined,
  kind: string,
): Promise<void> {
  const input = gateInputFromContext(ctx)
  // Multichat-aware gate: policy unlocks group/supergroup paths. Without
  // policy the legacy "DM-only or drop" behaviour is preserved by gate.ts.
  const decision = gateTelegramMessage(input, deps.config, deps.policy)
  if (decision.kind === 'drop') {
    deps.log.debug('inbound dropped', {
      reason: decision.reason,
      chat_type: input.chatType,
      kind,
      // sender_id / chat_id only at debug — operator can opt in via LOG_LEVEL.
      sender_id: input.senderId,
      chat_id: input.chatId,
    })
    return
  }

  // Group/supergroup addressing gate: only senders in `mention_allowlist`
  // (typically just the operator) may summon the bot via @-mention or
  // reply-to-bot. Silent drop — no reaction, no notify, no router dispatch.
  // DM passes through unchanged because isAddressedToBot returns true for
  // private chats regardless of the allowlist parameter.
  //
  // NOTE: the receive-time 👀 ack (two-stage reaction) is deliberately NOT
  // set here — it fires lower down, AFTER this addressing gate and the
  // policy/router misconfig guard, so it never lands on un-addressed or
  // dropped group traffic (the invariant the addressing tests pin). See the
  // "Two-stage reaction" block below.

  if (deps.policy && input.chatType !== 'private') {
    const addressed = isAddressedToBot(ctx, deps.policy.mention_allowlist)
    if (!addressed) {
      deps.log.debug('handlers.not_addressed', {
        chat_id: decision.chatId,
        user_id: decision.senderId,
        kind,
      })
      return
    }
  }

  // FIX-D M1 (2026-05-27) — policy/router XOR defence-in-depth.
  //
  // The server is supposed to wire `policy` and `router` together. A
  // wiring bug that supplies only `policy` would otherwise let group
  // traffic past the gate (policy unlocks the group branch) and into
  // `sendChannelNotification` (no router → fall through to legacy),
  // which leaks chat-specific traffic into the master legacy session.
  // The symmetric case (`router` without `policy`) is benign in
  // practice — gate.ts keeps the legacy DM-only behaviour — but we
  // still flag it as a wiring error so the operator notices.
  //
  // DM dispatch is unaffected: legacy notify of DMs is intentional in
  // single-chat builds.
  const hasPolicy = deps.policy !== undefined
  const hasRouter = deps.router !== undefined
  const isGroup = input.chatType === 'group' || input.chatType === 'supergroup'
  // Личка не-оператора идёт через роутер в свою сессию (изоляция по собеседникам,
  // этап 1b): иначе токены ПДн одного человека восстановятся в ответе другому.
  const isPersonalDm =
    input.chatType === 'private'
    && shouldRouteDmPerPerson(deps.config, hasRouter && hasPolicy, decision.senderId)
  if (isPersonalDm && deps.policy) {
    const refusal = checkDmRouterAccess(deps.policy, decision.chatId, decision.senderId)
    if (refusal !== null) {
      // Fail closed: в главную сессию не падаем, чтобы не смешать контексты.
      deps.log.warn('handlers.dm_router_refused — dropping personal dm', {
        reason: refusal,
        kind,
        hint: 'добавьте человека и его чат в chats/policy.yaml (allowlist.users, chats)',
      })
      return
    }
  }
  if (isPolicyRouterMisconfig(hasPolicy, hasRouter, isGroup)) {
    deps.log.error('handlers.policy_router_misconfig — dropping group dispatch', {
      chat_id: decision.chatId,
      user_id: decision.senderId,
      kind,
      has_policy: hasPolicy,
      has_router: hasRouter,
      chat_type: input.chatType,
      hint: 'policy and router MUST be wired together; configure both or neither',
    })
    return
  }

  // Two-stage reaction (2026-06-25). Set the fast "получил" ack 👀 HERE —
  // the message has now cleared the allowlist drop gate, the group
  // addressing gate, and the policy/router misconfig guard, so it is
  // committed to dispatch. Reacting only past those gates is what keeps 👀
  // off dropped / un-addressed traffic (the invariant the addressing tests
  // pin). This is the FIRST stage: the Stop hook (read-receipt-hook.ts →
  // POST /hooks/react) later UPGRADES it to 👌 ("прочитал/готово") once the
  // turn has actually read the message — so the two emojis carry distinct,
  // honest meanings (received vs read/done) and the busy-session "lie" that
  // motivated removing the old receive-time 👀 does not return.
  //
  // Fire-and-forget: a slow or rate-limited setMessageReaction must NEVER
  // delay dispatch of the message to the session. The rate-limited
  // telegramApi bounds its own time and we swallow errors to debug.
  //
  // Ordering note: setMessageReaction is NOT serialized against the later
  // Stop-hook 👌 (reactions skip the per-chat send FIFO). The 👌 can only be
  // requested after the turn ends, which is strictly after this 👀 is kicked
  // off — so in the common case 👀 lands first, then 👌. The only inversion
  // is if this 👀 is still mid-retry (e.g. a long 429 backoff) when a whole
  // turn finishes: the message could end up stuck on 👀. Rare, self-corrects
  // on the next turn's receipt, and strictly better than no eyes for minutes.
  // Занятость фиксируем ЗДЕСЬ, до открытия статуса и доставки: и то и другое
  // само делает сессию занятой, и проверка после них всегда давала бы «занят».
  // Это же значение решает, нужно ли подтверждение приёма (см. ack-taken.ts).
  const busyOnArrival = deps.watcher?.isBusy(decision.chatId) ?? false

  const ackMessageId = ctx.message?.message_id
  if (ackMessageId !== undefined) {
    void deps.telegramApi
      .setMessageReaction(decision.chatId, ackMessageId, '👀')
      .catch((err) => {
        deps.log.debug('receive-time ack reaction failed (ignored)', {
          chat_id: decision.chatId,
          message_id: ackMessageId,
          error: err instanceof Error ? err.message : String(err),
        })
      })
  }

  // Media build runs ONLY after the gate allows the message — never download
  // or transcribe for un-allowlisted senders. Mirrors gateway.py: download
  // path is guarded by allowlist check at 2117+ (auto_transcribe_group_voice
  // is invoked from already-allowlisted handlers).
  const descriptors = buildMedia ? await buildMedia() : []
  const renderedMedia = descriptors.map(renderMediaDescriptor)

  // Router path: route GROUP/supergroup chats to their per-chat tmux
  // session via the file-based inbox. Private DMs deliberately fall
  // through to the legacy sendChannelNotification path below so they
  // land in the master (channel-atlas) session — the operator's main
  // Telegram channel lives there, not in a spawned per-chat session
  // (explicit requirement 2026-05-28; matches the long-standing comments
  // that "DMs use the legacy notify path even in multichat builds").
  // For groups the router still takes full ownership — no fallback — so
  // the master session never sees traffic belonging to a different chat.
  if (deps.router && deps.policy && (isGroup || isPersonalDm)) {
    // Open a status before dispatch — symmetric with the legacy path so
    // the user sees "Печатает..." within a tick. Streaming is per-chat
    // gated inside StatusManager.start via shouldStreamForChat(policy,
    // chatId) — chats with `streaming: 'off'` (or chats absent from
    // policy) get a sentinel handle and no Telegram traffic.
    if (deps.statusManager && deps.config.status.enabled) {
      try {
        await deps.statusManager.start(decision.chatId, ctx.message?.message_id)
      } catch (err) {
        deps.log.warn('status start failed (continuing without status)', {
          chat_id: decision.chatId,
          error: err instanceof Error ? err.message : String(err),
        })
      }
    }

    // Extract media local paths from descriptors. Only `photo` carries
    // localPath today (downloaded inline in handleInboundPhoto); the
    // rest are pure metadata — the tmux session can call
    // `download_attachment` if it wants the bytes. We filter to defined
    // strings so the DTO never holds `undefined` entries.
    const mediaPaths = descriptors
      .map((m) =>
        m.kind === 'photo' && typeof m.localPath === 'string' ? m.localPath : undefined,
      )
      .filter((p): p is string => p !== undefined)

    // Reply-context payload: serialise via the same buildChannelContent
    // helper so the tmux side sees the identical `<reply>` block format
    // the master session would have received. Cheap defence against
    // schema drift between the two paths.
    const replyContext = ctx.message?.reply_to_message
      ? buildChannelContent({
          text: '',
          bot: deps.bot,
          reply: adaptReply(ctx.message.reply_to_message)!,
        })
      : undefined

    const inboundMsg: InboundMessage = {
      text: buildText(),
      chat_id: decision.chatId,
      user_id: decision.senderId,
      user:
        ctx.from?.username !== undefined
          ? ctx.from.username
          : ctx.from?.first_name !== undefined
            ? ctx.from.first_name
            : 'unknown',
      timestamp: new Date().toISOString(),
      ...(replyContext !== undefined ? { reply_context: replyContext } : {}),
      ...(mediaPaths.length > 0 ? { media_paths: mediaPaths } : {}),
      ...(ctx.message?.message_id !== undefined
        ? { message_id: String(ctx.message.message_id) }
        : {}),
    }

    deps.log.info('inbound dispatched to router', { kind, chat_id: decision.chatId })
    try {
      await deps.router.dispatch(inboundMsg)
      void ackTaken({
        telegramApi: deps.telegramApi,
        log: deps.log,
        chatId: decision.chatId,
        busy: busyOnArrival,
        ...(ctx.message?.message_id !== undefined
          ? { replyToMessageId: ctx.message.message_id }
          : {}),
      })
    } catch (err) {
      // Router errors are logged and swallowed inside dispatch() for the
      // pool/spawn/inbox-write branches, but a top-level throw is still
      // possible (e.g. policy mutation mid-flight). Surface as throw so
      // the poller dead-letters the update — symmetric with the legacy
      // sendChannelNotification path.
      throw new Error(
        `router dispatch failed — ${err instanceof Error ? err.message : String(err)}`,
      )
    }
    return
  }

  // Legacy path: MCP-notify the master Claude session. Kept for the
  // single-chat (DM-only) wiring; will be removed once all deployments
  // run multichat.
  const content = buildChannelContent({
    text: buildText(),
    bot: deps.bot,
    ...(ctx.message?.reply_to_message
      ? { reply: adaptReply(ctx.message.reply_to_message)! }
      : {}),
    ...(renderedMedia.length > 0 ? { mediaDescriptors: renderedMedia } : {}),
  })

  const event: ChannelEvent = {
    content,
    meta: buildMeta(decision, ctx),
  }

  // Open a status before notifying the channel — this way the user sees
  // "Печатает..." within a tick of sending their message, not after the
  // first tool call completes. Errors here are best-effort: a failed
  // sendMessage must not block delivery of the actual channel event.
  if (deps.statusManager && deps.config.status.enabled) {
    const replyTo = ctx.message?.message_id
    try {
      await deps.statusManager.start(decision.chatId, replyTo)
    } catch (err) {
      deps.log.warn('status start failed (continuing without status)', {
        chat_id: decision.chatId,
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  deps.log.info('inbound delivered', { kind, chat_id: decision.chatId })
  const delivered = await sendChannelNotification(deps.server, event, deps.log)
  if (!delivered) {
    // Throw so the poller dead-letters this update AND advances offset (it
    // does that on every handler throw). We never want infinite redelivery
    // for a notify-transport failure — the channel may be torn down.
    throw new Error('channel notify failed — message dead-lettered')
  }
  scheduleEnsureSubmit(event.content, deps.log)
  // Подтверждаем приём ТОЛЬКО здесь — после доказанной доставки. Не ждём:
  // подтверждение не должно задерживать обработку хода.
  void ackTaken({
    telegramApi: deps.telegramApi,
    log: deps.log,
    chatId: decision.chatId,
    busy: busyOnArrival,
    ...(ctx.message?.message_id !== undefined
      ? { replyToMessageId: ctx.message.message_id }
      : {}),
  })
}

// ─────────────────────────────────────────────────────────────────────
// Album path — buffer media-group items and emit ONE combined channel
// notification after `config.album.flush_ms` of silence. Mirrors
// gateway.py:3154-3234 (_buffer_media_group + _flush_media_group).
// ─────────────────────────────────────────────────────────────────────

// Try to route this update into the album buffer. Returns true if the
// item was buffered (caller MUST NOT continue with single-media path).
// Returns false when the message has no media_group_id or no buffer
// configured — caller proceeds with the existing gateAndNotify flow.
//
// Bug #1 (TASK-4): the buffer key is `${chatId}:${media_group_id}`, not
// the raw mgid. Telegram can re-use mgids across chats, so two chats
// sending an album within the same time window would otherwise merge —
// captions/media from chat B would dispatch under chat A's identity.
//
// Bug #2 (TASK-4): every fragment is persisted to disk BEFORE the buffer
// receives it. The poller advances its offset cursor as soon as the
// handler returns, so without this any of (a) plugin crash before the
// flush timer fires, (b) router/MCP failure inside the flush callback,
// (c) shutdown drain that fails — would silently lose fragments. The
// on-disk dir is the source of truth: the flush callback walks it,
// dispatches once, and only then drops the dir. On flush failure the
// dir is moved into `<state>/albums/dead-letter/`.
async function tryRouteToAlbumBuffer(
  ctx: Context,
  deps: HandlerDeps,
  buildDescriptors: () => Promise<MediaDescriptor[]>,
  kind: string,
): Promise<boolean> {
  const mgid = ctx.message?.media_group_id
  if (!mgid) return false
  if (!deps.albumBuffer) return false

  // Gate FIRST — never download/transcribe for non-allowlisted senders,
  // and never start an album buffer entry for a dropped sender either
  // (otherwise allowlisted noise could be merged into a denied bucket).
  const input = gateInputFromContext(ctx)
  const decision = gateTelegramMessage(input, deps.config, deps.policy)
  if (decision.kind === 'drop') {
    deps.log.debug('inbound dropped', {
      reason: decision.reason,
      chat_type: input.chatType,
      kind,
      sender_id: input.senderId,
      chat_id: input.chatId,
    })
    return true // we *handled* it (by dropping) — do NOT fall through
  }

  // FIX-D M1 (2026-05-27) — policy/router XOR defence-in-depth, mirrors
  // the same check in gateAndNotify. A group album buffered without a
  // router wired alongside policy would otherwise fall through to the
  // legacy notify path at flush time, leaking traffic into the master
  // session. Drop the whole album silently (no buffer entry, no
  // persistence) so even one bad fragment never enters the pipeline.
  const hasPolicy = deps.policy !== undefined
  const hasRouter = deps.router !== undefined
  const isGroup = input.chatType === 'group' || input.chatType === 'supergroup'
  if (isPolicyRouterMisconfig(hasPolicy, hasRouter, isGroup)) {
    deps.log.error('handlers.album.policy_router_misconfig — dropping group album', {
      chat_id: decision.chatId,
      user_id: decision.senderId,
      kind,
      has_policy: hasPolicy,
      has_router: hasRouter,
      chat_type: input.chatType,
      media_group_id: mgid,
      hint: 'policy and router MUST be wired together; configure both or neither',
    })
    return true
  }

  // FIX-D B1 (2026-05-27) — album aggregate addressing.
  //
  // Pre-FIX-D: a group fragment that wasn't itself addressed was dropped
  // here. That broke real albums: Telegram puts the caption/@mention on
  // ONE fragment (typically the first), and the rest arrive bare. The
  // captioned fragment would pass; siblings dropped silently → the agent
  // saw a one-photo "album" while the user thought they had sent 5.
  //
  // Post-FIX-D: buffer ALL allowlisted-sender fragments and record
  // per-fragment `addressedAtPush`. At flush time the dispatcher
  // aggregates with `.some(...)` — any addressed fragment ⇒ whole album
  // dispatches; zero addressed fragments ⇒ silent drop of the whole
  // album (legitimate group post, NOT an error → no dead-letter).
  //
  // DMs always evaluate to `true` (isAddressedToBot returns true for
  // private chat regardless of mention_allowlist), so private albums
  // behave exactly as before.
  const addressedAtPush = isAddressedToBot(ctx, deps.policy?.mention_allowlist)

  const descriptors = await buildDescriptors()
  const rendered = descriptors.map(renderMediaDescriptor)
  const caption = (ctx.message?.caption ?? '').trim()
  const reply = ctx.message?.reply_to_message
    ? adaptReply(ctx.message.reply_to_message)
    : undefined
  const mediaPaths = descriptors
    .map((m) => (m.kind === 'photo' && typeof m.localPath === 'string' ? m.localPath : undefined))
    .filter((p): p is string => p !== undefined)
  const entry: AlbumEntry = {
    descriptors: rendered,
    mediaPaths,
    caption,
    messageId: ctx.message?.message_id,
    reply,
    addressedAtPush,
  }

  // Open the status transient on first inbound — gateway.py does this
  // on EVERY message but for albums one "Печатает..." per album is more
  // honest about what's happening. We attempt on every push; status
  // manager dedups via isActive check internally (best-effort).
  //
  // FIX-D B1: gate on addressedAtPush. Unaddressed group fragments must
  // stay silent (no "Печатает..." in the chat). If ALL fragments turn
  // out unaddressed the album will be dropped at flush — flashing a
  // typing bubble for it would leak bot activity into a chat that did
  // not summon us.
  if (deps.statusManager && deps.config.status.enabled && addressedAtPush) {
    try {
      await deps.statusManager.start(decision.chatId, ctx.message?.message_id)
    } catch (err) {
      deps.log.warn('status start failed (continuing without status)', {
        chat_id: decision.chatId,
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  const dispatchDeps: AlbumDispatchDeps = {
    server: deps.server,
    config: deps.config,
    log: deps.log,
    bot: deps.bot,
    telegramApi: deps.telegramApi,
    ...(deps.statusManager !== undefined ? { statusManager: deps.statusManager } : {}),
    ...(deps.router !== undefined ? { router: deps.router } : {}),
    ...(deps.policy !== undefined ? { policy: deps.policy } : {}),
  }
  const chatIdAtPush = decision.chatId
  const senderIdAtPush = decision.senderId
  // Capture sender's display handle at push time — by the time the album
  // flushes the ctx is long gone, and the router DTO requires a `user`.
  const userAtPush =
    ctx.from?.username !== undefined
      ? ctx.from.username
      : ctx.from?.first_name !== undefined
        ? ctx.from.first_name
        : 'unknown'

  // Composite buffer key — see Bug #1 above. The same string is the
  // on-disk dir name for persistence.
  const bufferKey = compositeAlbumKey(chatIdAtPush, mgid)

  // Bug #2 — durability. Persist the fragment to disk BEFORE the
  // poller's offset advances past this update. If anything below this
  // line fails (timer cancellation, crash, flush failure), the
  // on-disk fragment is replayed by `recoverPendingAlbums` at the
  // next startup. Failure to persist degrades to "in-memory only,
  // same as pre-fix behaviour" — we still buffer + log the warning
  // so operators see persistence regressions, but we do not refuse
  // delivery: losing the fragment from disk is strictly worse than
  // losing it from memory (the user still wants their photo to
  // arrive when things are green).
  const meta: PersistedAlbumMeta = {
    chatId: chatIdAtPush,
    senderId: senderIdAtPush,
    user: userAtPush,
    mediaGroupId: mgid,
    kind,
    firstAt: Date.now(),
  }
  if (deps.statePaths?.root) {
    try {
      await persistFragment(deps.statePaths.root, bufferKey, meta, entry)
    } catch (err) {
      deps.log.warn('album persist failed (continuing in-memory only)', {
        kind,
        media_group_id: mgid,
        chat_id: chatIdAtPush,
        error: err instanceof Error ? err.message : String(err),
      })
    }
  }

  deps.albumBuffer.push(bufferKey, entry, (album) => {
    // Flush callback — dispatch once, then either drop the on-disk dir
    // (success) or move it to dead-letter (failure inside dispatch).
    // We fire-and-forget here because the buffer's timer is sync; the
    // actual delivery / cleanup races the next inbound but cannot
    // double-fire (the buffer entry is already deleted by the time
    // this callback runs).
    void (async () => {
      // `flushOk` is true for either real dispatch OR intentional
      // silent-drop (FIX-D B1: unaddressed group album, FIX-D M1:
      // wiring misconfig). Both are non-errors → drop the on-disk
      // dir. Only a thrown exception escalates to dead-letter.
      let flushOk = true
      try {
        await sendAlbumNotification(
          album,
          {
            chatId: chatIdAtPush,
            senderId: senderIdAtPush,
            user: userAtPush,
            mediaGroupId: mgid,
            kind,
          },
          dispatchDeps,
        )
      } catch (err) {
        flushOk = false
        deps.log.warn('album dispatch failed — moving to dead-letter', {
          kind,
          media_group_id: mgid,
          chat_id: chatIdAtPush,
          error: err instanceof Error ? err.message : String(err),
        })
      }
      if (!deps.statePaths?.root) return
      if (flushOk) {
        await dropAlbumDir(deps.statePaths.root, bufferKey).catch((rmErr: unknown) => {
          deps.log.warn('album cleanup failed (dir lingers; harmless)', {
            key: bufferKey,
            error: rmErr instanceof Error ? rmErr.message : String(rmErr),
          })
        })
      } else {
        await moveToAlbumDeadLetter(
          deps.statePaths.root,
          bufferKey,
          'sendAlbumNotification threw during flush',
        ).catch((dlErr: unknown) => {
          deps.log.warn('album dead-letter move failed', {
            key: bufferKey,
            error: dlErr instanceof Error ? dlErr.message : String(dlErr),
          })
        })
      }
    })()
  })
  deps.log.debug('album buffered', {
    kind,
    media_group_id: mgid,
    chat_id: decision.chatId,
    buffer_key: bufferKey,
  })
  return true
}

/** Outcome of {@link sendAlbumNotification}. The flush wrapper uses it
 *  to decide disk cleanup: `dispatched=true` ⇒ delivery succeeded, drop
 *  the dir. `dispatched=false` with `silentDrop` set ⇒ intentional drop
 *  (e.g. unaddressed group album, wiring misconfig), drop the dir
 *  without dead-lettering. A throw ⇒ delivery failed, dead-letter. */
export interface AlbumDispatchOutcome {
  dispatched: boolean
  /** Reason string when `dispatched=false`. Helps observability and
   *  lets tests assert the specific silent-drop branch that fired. */
  silentDrop?: string
}

// Build one combined channel notification from a flushed Album. Captions
// are merged with blank-line separators (matches gateway.py:3184-3193);
// media descriptors are concatenated in insertion order; meta carries
// album_size and media_group_id so the agent can recognise this as a
// single album rather than a deluge of photos.
export async function sendAlbumNotification(
  album: Album<AlbumEntry>,
  ids: {
    chatId: string
    senderId: string
    user: string
    mediaGroupId: string
    kind: string
  },
  deps: AlbumDispatchDeps,
): Promise<AlbumDispatchOutcome> {
  const isGroup = isGroupChatId(ids.chatId)
  // Альбом из лички не-оператора -- тоже через роутер (как одиночное сообщение).
  const isPersonalDm =
    !isGroup
    && shouldRouteDmPerPerson(
      deps.config,
      deps.router !== undefined && deps.policy !== undefined,
      ids.senderId,
    )
  if (isPersonalDm && deps.policy) {
    const refusal = checkDmRouterAccess(deps.policy, ids.chatId, ids.senderId)
    if (refusal !== null) {
      deps.log.warn('album.dm_router_refused — dropping personal dm album', {
        reason: refusal,
        kind: ids.kind,
        hint: 'добавьте человека и его чат в chats/policy.yaml (allowlist.users, chats)',
      })
      return { dispatched: false, silentDrop: 'dm_router_refused' }
    }
  }

  // FIX-D M1 (2026-05-27) — policy/router XOR defence-in-depth at the
  // dispatch site. If we somehow buffered a group album despite the
  // wiring being broken (e.g. recovery from a previous bad-build run),
  // silently drop instead of falling into legacy notify. The dir is
  // dropped by the flush wrapper because this is not a delivery
  // failure, just a wiring refusal.
  const hasPolicy = deps.policy !== undefined
  const hasRouter = deps.router !== undefined
  if (isPolicyRouterMisconfig(hasPolicy, hasRouter, isGroup)) {
    deps.log.error('album.policy_router_misconfig — dropping group album', {
      kind: ids.kind,
      chat_id: ids.chatId,
      media_group_id: ids.mediaGroupId,
      album_size: album.messages.length,
      has_policy: hasPolicy,
      has_router: hasRouter,
      hint: 'policy and router MUST be wired together; configure both or neither',
    })
    return { dispatched: false, silentDrop: 'policy_router_misconfig' }
  }

  // FIX-D B1 (2026-05-27) — aggregate addressing.
  //
  // Telegram puts the @mention/caption on exactly one fragment of an
  // album. Pre-FIX-D we filtered per-fragment at the gate, which dropped
  // every sibling and broke real albums. Now we buffer every allowlisted
  // fragment with a per-fragment `addressedAtPush` flag and aggregate
  // here: if ANY fragment was addressed at push time, the whole album
  // dispatches. If NONE were addressed (group post the user did not
  // direct at the bot), the album drops silently — legitimate content,
  // not an error, so no dead-letter.
  //
  // Back-compat with disk-recovered entries: `addressedAtPush` may be
  // undefined on entries written by pre-FIX-D builds. We treat undefined
  // as true (those builds only persisted addressed fragments at the gate).
  const aggregateAddressed = album.messages.some(
    (m) => m.addressedAtPush === undefined || m.addressedAtPush === true,
  )
  if (!aggregateAddressed) {
    deps.log.debug('album.not_addressed_aggregate — dropping silently', {
      kind: ids.kind,
      chat_id: ids.chatId,
      media_group_id: ids.mediaGroupId,
      album_size: album.messages.length,
    })
    return { dispatched: false, silentDrop: 'aggregate_not_addressed' }
  }

  // Merge captions: non-empty in order, joined by blank line. This matches
  // gateway.py's `"\n\n".join(captions)`. When every caption is empty the
  // merged text is empty — buildChannelContent skips it correctly.
  const captions = album.messages.map((m) => m.caption).filter((c) => c.length > 0)
  const mergedText = captions.join('\n\n')

  // Concatenate all media descriptors in insertion order.
  const combinedDescriptors: string[] = []
  for (const m of album.messages) {
    for (const d of m.descriptors) combinedDescriptors.push(d)
  }

  // First non-null reply wins. Albums rarely contain replies, but if the
  // user replied with the first photo of the album we forward that context.
  const reply = album.messages.find((m) => m.reply !== undefined)?.reply

  // Router path: GROUP albums go to the per-chat session (merged caption
  // + every downloaded media path). Private-DM albums fall through to the
  // legacy notify path below, landing in the master (channel-atlas)
  // session — symmetric with the single-message branch in gateAndNotify.
  // Reuse the `isGroup` local set above (isGroupChatId(ids.chatId)) — it
  // is the only group signal here since the original Context/chatType is
  // gone by album flush time. Channel-type posts never reach this path
  // (gate.ts drops chatType==='channel' before buffering), so the
  // negative-id check cannot misclassify a channel as a group here.
  if (deps.router && deps.policy && (isGroup || isPersonalDm)) {
    const combinedMediaPaths: string[] = []
    for (const m of album.messages) {
      for (const p of m.mediaPaths) combinedMediaPaths.push(p)
    }
    const replyContext = reply
      ? buildChannelContent({ text: '', bot: deps.bot, reply })
      : undefined
    // First available message_id in the album — Telegram attaches the
    // @mention to one fragment; any fragment's id anchors the quote-reply.
    const albumMessageId = album.messages.find(
      (m) => m.messageId !== undefined,
    )?.messageId
    const inboundMsg: InboundMessage = {
      text: mergedText,
      chat_id: ids.chatId,
      user_id: ids.senderId,
      user: ids.user,
      timestamp: new Date().toISOString(),
      ...(replyContext !== undefined ? { reply_context: replyContext } : {}),
      ...(combinedMediaPaths.length > 0 ? { media_paths: combinedMediaPaths } : {}),
      ...(albumMessageId !== undefined ? { message_id: String(albumMessageId) } : {}),
    }
    deps.log.info('album dispatched to router', {
      kind: ids.kind,
      chat_id: ids.chatId,
      media_group_id: ids.mediaGroupId,
      album_size: album.messages.length,
    })
    // Bug #2 (TASK-4): throw on router failure so the caller's
    // flush-callback can move the on-disk album dir into dead-letter
    // instead of silently logging "content lost".
    await deps.router.dispatch(inboundMsg)
    return { dispatched: true }
  }

  const content = buildChannelContent({
    text: mergedText,
    bot: deps.bot,
    ...(reply ? { reply } : {}),
    ...(combinedDescriptors.length > 0 ? { mediaDescriptors: combinedDescriptors } : {}),
  })

  const firstMessageId = album.messages[0]?.messageId
  const meta: Record<string, string> = {
    source: 'telegram',
    chat_id: ids.chatId,
    user_id: ids.senderId,
    ts: new Date().toISOString(),
    album_size: String(album.messages.length),
    media_group_id: ids.mediaGroupId,
  }
  if (firstMessageId !== undefined) {
    meta.message_id = String(firstMessageId)
  }

  const event: ChannelEvent = { content, meta }
  deps.log.info('album delivered', {
    kind: ids.kind,
    chat_id: ids.chatId,
    media_group_id: ids.mediaGroupId,
    album_size: album.messages.length,
  })
  const delivered = await sendChannelNotification(deps.server, event, deps.log)
  if (!delivered) {
    // Bug #2 (TASK-4): throw so the caller dead-letters the on-disk
    // album dir. Pre-fix this logged "content lost"; now persistence
    // gives us a recovery path.
    throw new Error(
      `album notify failed — channel transport refused delivery (mgid=${ids.mediaGroupId})`,
    )
  }
  scheduleEnsureSubmit(event.content, deps.log)
  return { dispatched: true }
}

// ─────────────────────────────────────────────────────────────────────
// Text handler — no media descriptors.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundText(ctx: Context, deps: HandlerDeps): Promise<void> {
  const text = messageText(ctx.message) ?? ''

  // Код подтверждения оригинала вложения: проверяется ПЕРВЫМ и по отправителю (from.id, в
  // группах тоже). Потреблённый код агенту не доставляется; чужой код не даёт разрешения.
  if (deps.mediaConsent !== undefined && ctx.chat !== undefined) {
    const consumed = await deps.mediaConsent.tryHandleText({
      fromUserId: ctx.from?.id,
      chatId: String(ctx.chat.id),
      text,
    })
    if (consumed) return
  }

  // Клиент поддержки в личке: до гейта, OOB и любой агентской логики.
  if (deps.clientRelay !== undefined && ctx.chat !== undefined && ctx.from !== undefined
    && isOutsiderDm(ctx, deps)) {
    await deps.clientRelay.handle({
      telegramUserId: ctx.from.id,
      chatId: ctx.chat.id,
      text,
    })
    return
  }

  // Two-stage reaction (2026-06-25). The fast 👀 "получил" ack is set in
  // gateAndNotify (the shared chokepoint every message type funnels through),
  // right after the allowlist + addressing + misconfig gates — so it appears
  // within ~1s of receipt instead of waiting for the turn to finish. The
  // Stop hook (scripts/read-receipt-hook.ts → POST /hooks/react) then UPGRADES
  // it to 👌 "прочитал/готово" once the message has actually been read in a
  // turn. The two emojis carry distinct, honest meanings (received vs
  // read/done): a busy session that has the message queued shows 👀, not 👌,
  // so the receipt never lies. Both stages cover every message type and both
  // the DM and per-chat multichat sessions uniformly.

  // Ответ цифрой на окно выбора, отправленное оператору. Съедается, только пока
  // окно открыто и пишет оператор в личку; иначе текст идёт агенту как обычно.
  if (deps.choiceDialog !== undefined) {
    const consumed = await deps.choiceDialog.tryHandleText({
      fromUserId: ctx.from?.id,
      chatType: ctx.chat?.type,
      text,
    })
    if (consumed) return
  }

  // FIX-T1 F3 (PRX-1 Phase 5, 2026-05-27): permission verdicts ALWAYS take
  // priority over the AskUserQuestion «Other» text consumer. Previously the
  // Other-text path ran first and would swallow a perfectly-formed
  // `yes <id>` / `no <id>` reply — the permission relay timed out and the
  // operator's intent was lost. SECURITY gate: live permission verdict
  // wins so the approve/deny channel cannot be hijacked by a parallel
  // AskUserQuestion prompt.
  //
  // DM-only guard: permission verdicts MUST come from a private chat. In a
  // group/supergroup/channel we fall through to the normal channel forward
  // so the agent still sees the text — we never emit a verdict from a
  // non-DM context.
  if (deps.permissionHooks && ctx.from?.id !== undefined && ctx.chat?.type === 'private') {
    const decision = parsePermissionTextReply(text)
    if (decision && isPermissionApprover(ctx.from.id, deps.config)) {
      if (deps.permissionHooks.isPending(decision.requestId)) {
        deps.permissionHooks.consumePending(decision.requestId)
        await deps.permissionHooks.emitVerdict(decision)
        const chatNum = ctx.chat?.id
        const msgId = ctx.message?.message_id
        if (chatNum !== undefined && msgId !== undefined) {
          const emoji = decision.behavior === 'allow' ? '✅' : '❌'
          try {
            await deps.telegramApi.setMessageReaction(String(chatNum), msgId, emoji)
          } catch (err) {
            deps.log.debug('permission text reply reaction failed', {
              chat_id: String(chatNum),
              message_id: msgId,
              error: err instanceof Error ? err.message : String(err),
            })
          }
        }
        deps.log.info('permission text verdict', {
          request_id: decision.requestId,
          behavior: decision.behavior,
        })
        return
      }
      deps.log.warn('permission text reply with unknown request_id', {
        request_id: decision.requestId,
      })
      // fall through — text might genuinely be "yes abcde fix it" if the user
      // ever starts a sentence that way. Channel sees the message.
    }
  }

  // Ответ на запрос MCP elicitation (да/нет, значение поля формы): только от разрешённого
  // отправителя в том же чате; команды «/» и непонятный текст идут агенту.
  // Стоит ПОСЛЕ решения по разрешению (`yes <id>` / `no <id>`): оно важнее вопроса сервиса.
  if (deps.elicitation !== undefined && ctx.chat !== undefined) {
    const consumed = await deps.elicitation.tryHandleText({
      chatId: String(ctx.chat.id),
      fromUserId: ctx.from?.id,
      text,
      ...(ctx.message?.date !== undefined ? { dateSec: ctx.message.date } : {}),
    })
    if (consumed) return
  }

  // PRX-1 TASK-2 (2026-05-27): AskUserQuestion «Other» text-reply
  // consumption. Runs AFTER the permission-reply gate so a live `yes <id>`
  // / `no <id>` verdict is never swallowed (FIX-T1 F3). The UI itself
  // enforces:
  //   - approver allowlist (only the operator may answer)
  //   - reply_to_message_id matches the awaiting prompt (FIX-T1 F4 — narrow
  //     hijack surface; only an explicit reply to «Введи ответ» consumes
  //     the awaiting slot, freeform text falls through to channel forward)
  if (
    deps.askUserQuestionUi
    && ctx.from?.id !== undefined
    && ctx.chat?.id !== undefined
  ) {
    const replyToId = ctx.message?.reply_to_message?.message_id
    const consumed = await deps.askUserQuestionUi.tryHandleOtherText({
      chatId: String(ctx.chat.id),
      fromUserId: ctx.from.id,
      text,
      ...(replyToId !== undefined ? { replyToMessageId: replyToId } : {}),
    })
    if (consumed) return
  }
  // OOB short-circuit: when the sender is allowed AND the chat is a DM AND
  // the text parses as a known /command, handle it inline and DO NOT fall
  // through to the normal channel notification. Mirrors gateway.py:3037-3133
  // (_is_oob_command + _handle_oob_command running on the producer thread
  // before the consumer ever sees the update).
  const parsed = parseOobCommand(text, deps.bot.username)
  if (parsed) {
    const chatType = ctx.chat?.type
    const chatId = ctx.chat?.id !== undefined ? String(ctx.chat.id) : undefined
    const senderId = ctx.from?.id !== undefined ? String(ctx.from.id) : undefined
    const senderNum = ctx.from?.id
    const chatNum = ctx.chat?.id
    // OOB-команды (/reset, /doctor и т.п.) управляют ГЛАВНОЙ сессией. Когда личка
    // разведена по людям, их выполняет только оператор: иначе любой из allowlist
    // мог бы перезапустить чужого агента.
    const routerActive = deps.router !== undefined && deps.policy !== undefined
    const allowedSender =
      senderNum !== undefined
      && deps.config.allowed_user_ids.includes(senderNum)
      && !shouldRouteDmPerPerson(deps.config, routerActive, String(senderNum))
    // Defence-in-depth: even DM from allowed user must come from a chat in
    // allowed_chat_ids. The allowlists can drift (chat list tighter than user
    // list); without this check an OOB command could run from an unverified
    // chat slot. Coerce config ids to string for comparison since the gate
    // does the same elsewhere.
    const allowedChatSet = new Set(deps.config.allowed_chat_ids.map((v) => String(v)))
    const allowedChat = chatNum !== undefined && allowedChatSet.has(String(chatNum))
    if (chatType === 'private' && chatId && senderId && allowedSender && allowedChat) {
      const oobCtx: OobContext = {
        chatId,
        senderId,
        config: deps.config,
        telegramApi: deps.telegramApi,
        log: deps.log,
        botId: deps.bot.id,
        stateDir: deps.statePaths.root,
        doctorRequestPath: resolveDoctorRequestPath(),
        resetRequestPath: resolveResetRequestPath(),
        ...(deps.statusManager
          ? {
              statusManager: {
                isActive: (id: string) => deps.statusManager!.isActive(id),
                cancel: (id: string, reason: string) => deps.statusManager!.cancel(id, reason),
              },
            }
          : {}),
      }
      const result = await handleOobCommand(parsed, oobCtx)
      await executeOobResult(result, oobCtx, deps.server)
      return
    }
  }

  // PR-A3 watcher hook (after OOB resolution, before gate/notify): if Claude
  // is mid-tool for this chat, auto-reply «<агент> занят». Gated on the
  // allowlist — only allowed senders in allowed chats can trigger it.
  // Fire-and-forget — channel-notification latency must NOT depend on the
  // auto-reply round-trip. Auto-reply does NOT replace the channel notification
  // — gateAndNotify still runs below so Claude sees the message normally.
  maybeTriggerWatcher(ctx, deps)
  await gateAndNotify(ctx, deps, () => text, undefined, 'text')
}

// ─────────────────────────────────────────────────────────────────────
// Photo — picks largest size, downloads to inbox after the gate allows.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundPhoto(ctx: Context, deps: HandlerDeps): Promise<void> {
  // PR-A3: same watcher hook as text. Media handlers must surface
  // «<агент> занят» too — otherwise a busy-session photo/voice silently waits.
  maybeTriggerWatcher(ctx, deps)
  const buildPhoto = async (): Promise<MediaDescriptor[]> => {
    const sizes = ctx.message?.photo
    if (!sizes || sizes.length === 0) return []
    // Telegram photo array is sorted ascending by resolution — pick last.
    const largest = sizes[sizes.length - 1]
    if (!largest) return []

    const localPath = await downloadPhotoToInbox(
      deps.botApi,
      deps.botToken,
      largest.file_id,
      deps.statePaths.inbox,
      deps.localApi !== undefined ? { localApi: deps.localApi } : {},
    )

    const md: MediaDescriptor = {
      kind: 'photo',
      fileId: largest.file_id,
      ...(largest.file_unique_id !== undefined ? { uniqueId: largest.file_unique_id } : {}),
      ...(localPath !== undefined ? { localPath } : {}),
      ...(largest.width !== undefined ? { width: largest.width } : {}),
      ...(largest.height !== undefined ? { height: largest.height } : {}),
      ...(largest.file_size !== undefined ? { size: largest.file_size } : {}),
    }
    return [md]
  }
  if (await tryRouteToAlbumBuffer(ctx, deps, buildPhoto, 'photo')) return
  await gateAndNotify(ctx, deps, () => ctx.message?.caption ?? '', buildPhoto, 'photo')
}

// ─────────────────────────────────────────────────────────────────────
// Document — pure metadata, no download. Claude triggers download via the
// download_attachment tool when needed.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundDocument(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  const buildDoc = async (): Promise<MediaDescriptor[]> => {
    const doc = ctx.message?.document
    if (!doc) return []
    const md: MediaDescriptor = {
      kind: 'document',
      fileId: doc.file_id,
      ...(doc.file_name !== undefined ? { name: doc.file_name } : {}),
      ...(doc.mime_type !== undefined ? { mime: doc.mime_type } : {}),
      ...(doc.file_size !== undefined ? { size: doc.file_size } : {}),
    }
    return [md]
  }
  if (await tryRouteToAlbumBuffer(ctx, deps, buildDoc, 'document')) return
  await gateAndNotify(ctx, deps, () => ctx.message?.caption ?? '', buildDoc, 'document')
}

// ─────────────────────────────────────────────────────────────────────
// Voice — calls the local voice-transcriber if its token is set. Transcript folds into
// the descriptor; failure does not crash.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundVoice(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  await gateAndNotify(
    ctx,
    deps,
    () => ctx.message?.caption ?? '',
    async () => {
      const voice = ctx.message?.voice
      if (!voice) return []

      const transcription = await maybeTranscribeVoice(
        {
          fileId: voice.file_id,
          ...(voice.duration !== undefined ? { durationSec: voice.duration } : {}),
          ...(voice.file_size !== undefined ? { size: voice.file_size } : {}),
          ...(voice.mime_type !== undefined ? { mime: voice.mime_type } : {}),
          downloadFile: (fileId: string) =>
            deps.telegramApi.downloadFile(fileId, deps.statePaths.inbox),
        },
        deps.config,
        deps.env,
      )

      if (transcription.status === 'failed' || transcription.status === 'skipped') {
        deps.log.warn('voice transcription failed', {
          status: transcription.status,
          error: transcription.errorMessage,
        })
      }

      const md: MediaDescriptor = {
        kind: 'voice',
        fileId: voice.file_id,
        ...(voice.mime_type !== undefined ? { mime: voice.mime_type } : {}),
        ...(voice.file_size !== undefined ? { size: voice.file_size } : {}),
        ...(voice.duration !== undefined ? { durationSec: voice.duration } : {}),
        ...(transcription.transcript !== undefined
          ? { transcript: transcription.transcript }
          : {}),
        transcriptionStatus: transcription.status,
      }
      return [md]
    },
    'voice',
  )
}

// ─────────────────────────────────────────────────────────────────────
// Audio — metadata only (title/performer for songs).
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundAudio(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  const buildAudio = async (): Promise<MediaDescriptor[]> => {
    const audio = ctx.message?.audio
    if (!audio) return []
    const md: MediaDescriptor = {
      kind: 'audio',
      fileId: audio.file_id,
      ...(audio.file_name !== undefined ? { name: audio.file_name } : {}),
      ...(audio.title !== undefined ? { title: audio.title } : {}),
      ...(audio.performer !== undefined ? { performer: audio.performer } : {}),
      ...(audio.mime_type !== undefined ? { mime: audio.mime_type } : {}),
      ...(audio.file_size !== undefined ? { size: audio.file_size } : {}),
      ...(audio.duration !== undefined ? { durationSec: audio.duration } : {}),
    }
    return [md]
  }
  if (await tryRouteToAlbumBuffer(ctx, deps, buildAudio, 'audio')) return
  await gateAndNotify(ctx, deps, () => ctx.message?.caption ?? '', buildAudio, 'audio')
}

// ─────────────────────────────────────────────────────────────────────
// Video — metadata only.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundVideo(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  const buildVideo = async (): Promise<MediaDescriptor[]> => {
    const video = ctx.message?.video
    if (!video) return []
    const md: MediaDescriptor = {
      kind: 'video',
      fileId: video.file_id,
      ...(video.file_name !== undefined ? { name: video.file_name } : {}),
      ...(video.mime_type !== undefined ? { mime: video.mime_type } : {}),
      ...(video.file_size !== undefined ? { size: video.file_size } : {}),
      ...(video.duration !== undefined ? { durationSec: video.duration } : {}),
      ...(video.width !== undefined ? { width: video.width } : {}),
      ...(video.height !== undefined ? { height: video.height } : {}),
    }
    return [md]
  }
  if (await tryRouteToAlbumBuffer(ctx, deps, buildVideo, 'video')) return
  await gateAndNotify(ctx, deps, () => ctx.message?.caption ?? '', buildVideo, 'video')
}

// ─────────────────────────────────────────────────────────────────────
// Video note — round selfie videos. Always square, no name/mime in the
// Telegram object (only length+duration+thumb).
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundVideoNote(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  await gateAndNotify(
    ctx,
    deps,
    () => '',
    async () => {
      const note = ctx.message?.video_note
      if (!note) return []
      const md: MediaDescriptor = {
        kind: 'video_note',
        fileId: note.file_id,
        ...(note.file_size !== undefined ? { size: note.file_size } : {}),
        ...(note.duration !== undefined ? { durationSec: note.duration } : {}),
      }
      return [md]
    },
    'video_note',
  )
}

// ─────────────────────────────────────────────────────────────────────
// Sticker — emoji + optional set name.
// ─────────────────────────────────────────────────────────────────────

export async function handleInboundSticker(ctx: Context, deps: HandlerDeps): Promise<void> {
  maybeTriggerWatcher(ctx, deps)
  await gateAndNotify(
    ctx,
    deps,
    () => '',
    async () => {
      const sticker = ctx.message?.sticker
      if (!sticker) return []
      const md: MediaDescriptor = {
        kind: 'sticker',
        fileId: sticker.file_id,
        ...(sticker.emoji !== undefined ? { emoji: sticker.emoji } : {}),
        ...(sticker.set_name !== undefined ? { setName: sticker.set_name } : {}),
        ...(sticker.file_size !== undefined ? { size: sticker.file_size } : {}),
      }
      return [md]
    },
    'sticker',
  )
}
