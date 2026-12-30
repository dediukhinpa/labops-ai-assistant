<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/labops-logo-dark.svg">
    <img src="assets/labops-logo.svg" alt="LabOps.ai" width="280">
  </picture>
</p>

<h1 align="center">labops-tg-plugin</h1>

<p align="center"><em>операционка с AI изнутри профессии</em></p>

<p align="center">
  <a href="https://labopsai.pro"><img src="https://img.shields.io/badge/%F0%9F%8C%90%20labopsai.pro-6E56CF?style=for-the-badge" alt="labopsai.pro"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Proprietary-CC2B2B?style=for-the-badge" alt="License: Proprietary"></a>
  <img src="https://img.shields.io/badge/Built%20by-LabOps.ai-111111?style=for-the-badge" alt="Built by LabOps.ai">
</p>

<p align="center"><a href="README.md">English</a> · <a href="README.ru.md"><b>Русский</b></a></p>

<p align="center">
  <b>Система labops:</b>
  <b>tg-plugin</b> ·
  <a href="https://github.com/dediukhinpa/labops-second-brain">second-brain</a> ·
  <a href="../agent-architecture">agent-architecture</a>
</p>

<p align="center">
  <img src="assets/demo.ru.svg" alt="Демо: Telegram-чат — приём → 👀 → ответ → 👌" width="560">
</p>
<p align="center"><sub><i>Иллюстративный мокап двухстадийных реакций (👀 получил → 👌 готово) — это не запись экрана.</i></sub></p>

---

## Что это

Плагин Claude Code (runtime на [Bun](https://bun.sh), язык TypeScript), который превращает обычную сессию `claude` в **долгоживущего Telegram-агента**: ваш агент живёт постоянной сессией на сервере и общается с вами в Telegram — текстом, голосом, с медиа, реакциями статуса и интерактивными кнопками. Он регистрируется как **MCP-сервер внутри живой сессии Claude Code**, поэтому Telegram — это просто канал ввода/вывода: тот же контекст, память и инструменты, что у вас уже есть, а не новый headless-процесс на каждое сообщение. Часть архитектуры **labops** (см. также [`labops-second-brain`](#часть-labops) и [`agent-architecture`](#часть-labops)). В рое на **Codex CLI** этот же плагин сам управляет `codex app-server` — см. [Харнес Codex](#харнес-codex-плагин-как-драйвер).

---

## Быстрый старт

**Требования:** не нужны — `install.sh` автоматически доустанавливает `bun ≥ 1.3`, `tmux`,
`claude ≥ v2.1.80`, если чего-то нет.

**Встроен в монорепозиторий `labops-ai-assistant`.** Этот плагин — встроенный компонент (`tg-plugin/`) рядом с [`agent-architecture`](../agent-architecture). **Единый корневой `install.sh`** (в корне монорепозитория) ставит его за вас в рамках общей установки — собственный `install.sh` компонента руками не запускаете (корневой сам его вызывает, а он остаётся доступен в `tg-plugin/`, если вдруг понадобится напрямую). BotFather, токен бота и `channel.env` каждого агента создаёт интерактивно `skills/create-agent/new-agent.sh` из `agent-architecture` — отдельно на агента; он же сам раскладывает встроенный плагин в воркспейс каждого нового агента (`~/.claude-lab/<agent>/.claude/labops-tg-plugin`) — **приватной копией**, а не симлинком (общим остаётся только `node_modules`), поэтому правка в монорепозитории не доезжает до живого агента, пока плагин не переразложат. Просто выполните из корня монорепозитория:

```bash
bash install.sh
```

**Ставите плагин отдельно** (вне монорепозитория, без общей памяти)? Он по-прежнему может работать сам по себе — но внутри этого репозитория корневой `install.sh` выше и есть правильный путь. Для полностью отдельной установки каталога `~/.claude-lab/<agent>/` тут нет и не будет — это собственное соглашение `agent-architecture`. Клонируйте внутрь **папки `.claude` вашего собственного workspace** — там, где уже лежит (или будет лежать) `CLAUDE.md` этого агента: корень проекта, либо просто домашняя директория, если агент один и глобальный. Claude Code ищет `CLAUDE.md`, поднимаясь вверх от рабочего каталога плагина — поэтому плагин должен лежать внутри того же дерева, см. [`docs/02-where-to-place-plugin.md`](docs/02-where-to-place-plugin.md). Настройте вручную:

1. Создайте бота у [@BotFather](https://t.me/BotFather) → получите токен; свой user_id — у [@userinfobot](https://t.me/userinfobot) — пошагово в [`docs/telegram-setup.md`](docs/telegram-setup.md).
2. Заполните `channel.env` минимальными переменными:
   - `TELEGRAM_BOT_TOKEN` — токен от BotFather
   - `TELEGRAM_EXPECTED_BOT_ID` — число до `:` в токене (anti-spoof)
   - `TELEGRAM_ALLOWED_USER_IDS` — CSV разрешённых user_id
   - `TELEGRAM_ALLOWED_CHAT_IDS` — CSV разрешённых chat_id
   - `TELEGRAM_WORKSPACE_ROOT` — корень workspace агента
   - `TELEGRAM_STATE_DIR` — state-каталог агента
3. Запустите `./install.sh` (ставит зависимости и хуки, затем прогоняет тесты).

```bash
# Клонировать ВНУТРЬ папки .claude вашего workspace (расположение критично —
# см. docs/02). <your-workspace> — там, где лежит CLAUDE.md этого агента:
# корень проекта, либо $HOME для одного глобального агента.
git clone <this-repo> <your-workspace>/.claude/labops-tg-plugin
cd <your-workspace>/.claude/labops-tg-plugin
./install.sh
```

> [!TIP]
> Входящие сообщения тянутся **long-poll PULL** (`getUpdates`) — **публичный IP/домен/TLS не нужны**.

> [!IMPORTANT]
> «webhook-server» — это внутренний `127.0.0.1` для маршрутизации хуков Claude Code, **не** Telegram-webhook.

По умолчанию режим **один агент, только личные DM**; multichat (несколько чатов/групп) — **opt-in**.

> [!NOTE]
> **Платформа:** целевая — **Linux + systemd**; на macOS/без systemd можно запустить вручную, но не как сервис.

---

## Чем это отличается от «бота поверх API»

Наивный Telegram-бот для LLM на каждое сообщение поднимает новый headless-процесс (`claude -p` / Agent SDK), заново грузит контекст и платит за это отдельным billing-пулом. Это дорого, медленно и без памяти между ходами.

**labops-tg-plugin работает иначе:** он регистрируется как **MCP-сервер внутри живой сессии Claude Code**. Сессия одна, держится постоянно (под tmux + автостарт), Telegram — это просто канал ввода/вывода к ней.

| | «Бот поверх API» (`claude -p`) | **labops-tg-plugin** |
|---|---|---|
| Процесс на сообщение | новый каждый раз | один долгоживущий |
| Контекст между ходами | теряется / перегружается | сохраняется |
| Биллинг | отдельный SDK-пул | ваша обычная сессия/подписка |
| Память, скиллы, хуки | надо прокидывать вручную | работают как в обычном Claude Code |
| Статус «агент думает» | нет | двухстадийные реакции (👀/👌) |

---

## Возможности

| Возможность | Что делает | Модуль |
|---|---|---|
| **Telegram-канал** | приём/отправка сообщений долгоживущей сессии | `telegram/`, `router/` |
| **Долгий poll (pull)** | `getUpdates` long-poll — без публичного IP и без Telegram-webhook | `telegram/poller.ts` |
| **Двухстадийные реакции** | 👀 «получил» сразу, 👌 «готово» в конце хода | `status/`, `telegram/handlers.ts` |
| **Голосовые** | приём voice → транскрибация → текст агенту (и ответ голосом, опционально) | `telegram/media.ts` |
| **Медиа и альбомы** | фото/документы/группы вложений с буферизацией | `telegram/album-buffer.ts`, `media.ts` |
| **AskUserQuestion** | интерактивные кнопки-варианты прямо в Telegram | `channel/ask-user-question.ts` |
| **Permission-prompt** | подтверждение опасных действий (sudo и т.п.) кнопками | `channel/permissions.ts` |
| **Multichat** | один сервер обслуживает несколько чатов/тредов | `router/multichat-router.ts` |
| **Память хода** | запись turn'ов в `active/episodic.md` + verbose-jsonl (опционально) | `memory/` |
| **HTML-фильтр** | безопасная конвертация терминального вывода в Telegram-HTML | `safety/html-validator.ts`, `format/html.ts` |
| **Rate-limit & redact** | соблюдение лимитов Telegram API, маскирование секретов | `safety/rate-limited-telegram-api.ts`, `safety/redact.ts` |

---

## Архитектура: три «лица» одного процесса

Один Bun-процесс (`src/server.ts`) одновременно играет три роли:

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
flowchart LR
    subgraph proc["Один процесс: bun src/server.ts"]
        MCP["① MCP stdio-сервер<br/>инструменты канала для Claude"]
        POLL["② Telegram long-poller<br/>getUpdates (pull)"]
        HOOK["③ Webhook-сервер :6000+<br/>для Claude Code hooks"]
    end

    TG["Telegram Bot API"] -- "getUpdates (long-poll)" --> POLL
    POLL -- "MCP notification<br/>notifications/claude/channel" --> SESSION

    SESSION["Живая сессия Claude Code<br/>(tmux, автостарт)"]
    SESSION <-->|stdio| MCP
    SESSION -- "PreToolUse / Stop / ..." --> HOOK
    HOOK -- "реакции, прогресс" --> TG
    MCP -- "ответы, кнопки" --> TG

    classDef brand fill:#8B5CF6,stroke:#6D28D9,color:#ffffff,font-weight:bold
    classDef ext fill:#CCFBF1,stroke:#0D9488,color:#0F766E
    classDef store fill:#FEF3C7,stroke:#D97706,color:#92400E
    classDef sys fill:#E2E8F0,stroke:#334155,color:#1E293B
    linkStyle default stroke:#8B5CF6,stroke-width:1.5px
    class MCP,SESSION brand
    class TG ext
    class POLL,HOOK sys
```

1. **MCP stdio-сервер** — регистрируется в `.mcp.json` сессии как `labops-channel`; даёт Claude инструменты канала (ответить в чат, задать вопрос с кнопками, запросить permission).
2. **Telegram long-poller** — тянет апдейты через `getUpdates` (**pull**, не webhook): не нужен публичный IP/домен/TLS, работает за NAT. Входящее сообщение он отдаёт сессии как **MCP-notification** `notifications/claude/channel`.
3. **Внутренний webhook-сервер** (`127.0.0.1:6000+`) — слушает **хуки Claude Code** (`PreToolUse`/`PostToolUse`/`Stop` и др.), чтобы рисовать двухстадийные реакции. Это **не** Telegram-webhook — чисто локальная интеграция с хуками.

> [!IMPORTANT]
> Входящее сообщение НЕ идёт через webhook-сервер. Poller → MCP-notification → сессия. Webhook-сервер дёргают только эфемерные хуки самой сессии Claude Code.

**Почему именно так:**

- **Plugin, а не gateway.** Канал живёт внутри сессии, а не поднимает сессию на каждый ход. Один контекст, одна память, один биллинг. (Подробно — [`docs/01-what-is-this.md`](docs/01-what-is-this.md).)
- **Pull (long-poll), а не push (webhook).** `getUpdates` снимает требование публичного входящего endpoint'а — агент ставится на любой VPS за NAT без домена и сертификата.
- **Разделение каналов управления.** Пользовательский ввод (Telegram → MCP-notification) и сигналы жизненного цикла (Claude hooks → локальный webhook) идут разными путями и не мешают друг другу.
- **Идемпотентность статуса.** Реакции/прогресс — отдельный слой (`status/`), который только отражает состояние и устойчив к повторам и rate-limit'ам Telegram.
- **Безопасность по умолчанию.** Allowlist по user_id/chat_id, anti-spoof проверка bot_id, redaction секретов в исходящем, валидатор HTML — см. [Безопасность](#безопасность).

### Поток входящего сообщения

```mermaid
%%{init: {'theme':'base','themeVariables':{'primaryColor':'#EDE9FE','primaryTextColor':'#4C1D95','primaryBorderColor':'#8B5CF6','lineColor':'#8B5CF6','secondaryColor':'#F1F5F9','tertiaryColor':'#ffffff','clusterBkg':'transparent','clusterBorder':'#B794F4','fontFamily':'Helvetica,Arial,sans-serif'}}}%%
sequenceDiagram
    participant U as Пользователь (Telegram)
    participant P as Poller (getUpdates)
    participant S as Сессия Claude Code
    participant H as Webhook (hooks)
    participant TG as Telegram API

    U->>P: сообщение
    P->>TG: setMessageReaction 👀  (получил)
    P->>S: MCP notification (текст/медиа)
    Note over S: агент думает, вызывает инструменты
    S->>TG: ответ (через MCP-инструмент канала)
    S->>H: Stop (ход завершён)
    H->>TG: setMessageReaction 👌  (готово)
```

---

## Харнес Codex: плагин как драйвер

Если рой работает на **Codex CLI** вместо Claude Code (первый вопрос установщика, см. [`agent-architecture/docs/codex-harness.ru.md`](../agent-architecture/docs/codex-harness.ru.md)), этот же плагин работает в **режиме драйвера** (`LABOPS_HARNESS=codex`, его ставит оркестрация по `~/.claude-lab/shared/swarm.env`). Telegram-часть — поллер, allowlist, голос, медиа, кнопки, статус, зеркало прогресса — тот же код; меняется то, кто кем управляет:

- **Плагин — главный процесс.** Watchdog запускает его в tmux-сессии агента (терминального приложения там нет), а плагин запускает `codex app-server` своим дочерним процессом и общается с ним по JSON-RPC (stdio). Код: [`plugin/src/harness/codex/`](plugin/src/harness/codex/).
- **Инструменты канала по HTTP.** `reply`, реакции, отправку файлов и скачивание вложений Codex получает как MCP-сервер на внутреннем порту плагина (`127.0.0.1:6000+`, путь `/mcp`) с защитой случайным Bearer, который создаётся при каждом старте, — вместо stdio MCP.
- **Одна долгая нить, восстанавливается после перезапуска.** Id нити хранится в каталоге состояния канала; если продолжить не удалось, начинается новая нить.
- **Одна очередь входов.** Сообщения Telegram, задачи с доски (поллер задач кладёт их файлами в `state/codex-inbox/` рабочей папки) и доставки через webhook идут в одну очередь. Сообщение из чата идущего хода добавляется в этот ход (`turn/steer`); остальные ждут конца хода.
- **Реакции и статус — из событий.** 👀 — сообщение взято в работу, 👌 — ход закончен; события app-server переводятся в формат хуков, который уже понимает код статуса и прогресса, — хуки Claude Code не регистрируются.
- **Ответ доходит до чата без `reply`.** Финальное сообщение агента в конце хода уходит в чат, который начал ход; `reply` нужен для промежуточных сообщений и файлов, один и тот же текст дважды не отправляется. Упавший ход даёт короткое предупреждение.
- **Вопросы** Codex становятся кнопками Telegram; запросы подтверждения отклоняются и пишутся в журнал (ожидается `approval_policy = never`).
- **Хуки памяти** (session-start, stop, precompact, heartbeat, brain-flush) запускает драйвер — это те же скрипты рабочей папки, что вызывает Claude Code.
- **`/reset`** выполняет сам плагин: сброс памяти в общий мозг, пересборка `AGENTS.md`, новая нить. **`/doctor`** уходит watchdog, как на Claude. **`/stop`** прерывает ход и ставит активную цель на паузу. **`/goal`** (только Codex) — цель на много шагов: `/goal текст`, `/goal`, `/goal pause|resume|clear`; подробнее — [цели](../agent-architecture/docs/codex-harness.ru.md#8-цели-goal).
- Токены бота, webhook, голоса и поддержки убираются из окружения, которое получают Codex и его команды.
- `multichat` (отдельные сессии на человека) в режиме драйвера пока не поддерживается — плагин пишет предупреждение и работает одной сессией.
- Отдельный [`webhook-listener/`](webhook-listener/) (разовые задачи от других агентов) в рое на Codex запускает `codex exec` вместо `claude -p` — в рабочей папке агента и с `CODEX_HOME` агента, так что задача идёт через ту же модель, тот же pii-proxy и с тем же доступом к second-brain.
- **Обязательный защитный хук (необязательно, `CODEX_REQUIRED_HOOK`).** Значение — команда хука PreToolUse ровно как в `$CODEX_HOME/hooks.json`. Пока хук не загружен в нить, выключен, асинхронный, не подтверждён, проверяет не все инструменты (`matcher`) или не отказывает на проверочном входе `[]`, драйвер не начинает ходы, завершается и предупреждает оператора. Отказ — это код 2 **и** причина в stderr: код 2 без причины Codex 0.171 пропускает. Подтверждает хук владелец: `bun scripts/codex-hook-trust.ts --yes` (нужны `CODEX_HOME`, `AGENT_WORKSPACE`, `CODEX_REQUIRED_HOOK`), после правки `hooks.json` — заново. Ограничения — в [`SECURITY.md`](SECURITY.md).
- **pii-proxy упал → напрямую.** Если pii-proxy агента перестал отвечать, драйвер продолжает работать без него (решение владельца 23.11.2026): конца текущего хода не ждёт — прерывает его (`turn/interrupt`), перезапускает `codex app-server` с адресом провайдера прямо на `chatgpt.com`, продолжает ту же нить и повторяет вход того же хода (успевший закончиться ход не повторяется). Обратно через прокси переключается только между ходами. Сессии multichat следуют тому же режиму: в `chats/.claude/settings.json` адрес прокси убирается в режиме «напрямую» и возвращается при восстановлении; живая сессия в старом режиме закрывается между ходами и поднимается заново следующим сообщением. Режим берётся из `~/.claude-lab/<агент>/.claude/state/pii-mode`, его пишет watchdog (`LABOPS_PII_MODE_FILE`). Пока прокси лежит, ПДн не маскируются; оператору приходит сообщение в Telegram. webhook-listener делает то же для своих задач.

В рое на Codex `install.sh` этого компонента не ставит Claude Code и не регистрирует хуки Claude Code.

---

## Подключение сервисов: запросы MCP elicitation и обновление инструментов

Когда сервер MCP (календарь, почта, облако) посреди вызова просит человека, плагин передаёт запрос в Telegram **обычным текстом, без кнопок**. Работает для обоих харнесов (Codex: `mcpServer/elicitation/request`; Claude: хук `Elicitation` через `POST /hooks/elicitation`).

- **Ссылка (режим url):** ссылка уходит текстом (названы сервер и сайт, предупреждение, что пароли вводят только на странице), запрос сразу получает `accept` («ссылка показана»); завершение отслеживает сам сервер. Та же пара сервер+ссылка (или тот же elicitationId) в пределах времени второй раз не отправляется. Только `https`, без логина и пароля в адресе.
- **Подтверждение (форма без полей):** «ответьте да или нет» с сокращёнными параметрами вызова (до 500 знаков). Только точные слова (да/разрешаю/yes, нет/отклонить/no). Непонятный ответ съедается один раз с пояснением; второй непонятный подряд — отказ, а этот текст уходит агенту.
- **Форма с полями:** по одному вопросу в сообщении (строка, число, да/нет, выбор, несколько вариантов); неверный ответ переспрашивается до 2 раз, `отмена`, `стоп` или `не надо` — отказ, `-` пропускает необязательное поле. Больше 6 полей или неизвестная схема — отказ.
- **Секретные поля** (пароль, токен, API-ключ, код из СМС/OTP, номер карты) не спрашиваются: отказ с объяснением. Секрет распознаётся по имени и описанию поля, поэтому необычно названное поле может не распознаться.
- Отвечать нужно **текстом**: голосовое не считается ответом (агент получит расшифровку, а вопрос будет отклонён).
- Отвечать может только пользователь, которого пускает гейт (`allowed_user_ids` или список multichat), в том же чате; сообщения, начинающиеся с `/`, не перехватываются. Один активный запрос на чат, остальные ждут в очереди; предел времени идёт и на очередь. Тихие и фоновые ходы (нет входа из Telegram или `connect_service`) никого не беспокоят: формы и ссылки отклоняются, про подтверждения на Codex см. режим ниже.

`TELEGRAM_ELICITATION_TIMEOUT_SEC` — сколько ждать человека (по умолчанию 300).

**Codex: режим `LABOPS_CODEX_ELICITATION`** (окружение агента). При `approval_policy = never` codex 0.171.0 сам принимает подтверждения без полей, а формы и ссылки сам отклоняет, и до плагина ничего не доходит. Так и остаётся по умолчанию (`off`): обновление плагина не меняет политику разрешений у работающих агентов, а описанный выше показ запросов человеку на Codex **выключен**. Включается только явно — `on` или `strict`; тогда нити идут с политикой `granular` (только `mcp_elicitations`):
- собственное разрешение codex на вызов инструмента (`codex_approval_kind: mcp_tool_call`) принимается всегда и без вопроса — общая память и подключённые сервисы работают как раньше;
- подтверждения, формы и ссылки от самого сервиса приходят человеку в его ходе;
- в фоновом и тихом ходе подтверждение без полей принимается, как раньше, а формы и ссылки отклоняются. `strict` отклоняет в фоне и подтверждения.

`off` возвращает нити `never`. Политику нить запоминает, а старые версии плагина отклоняют все запросы подряд, поэтому если режим был `on` или `strict`, **перед откатом плагина** запустите агента один раз с `LABOPS_CODEX_ELICITATION=off`, иначе в старой версии перестанут работать все пишущие вызовы MCP.

**Обновление инструментов (Codex).** Файл в `state/codex-inbox/` может содержать `chat_id`, `refresh_tools: true` и `ts` (мс). Перед ходом такого входа драйвер между ходами перезапускает `codex app-server` и продолжает **ту же нить** (`thread/resume`, никогда `thread/start`); если текущий app-server запущен позже `ts`, перезапуска нет. Такой вход никогда не дописывается вдогонку в идущий ход.

## Двухстадийные реакции 👀 → 👌

Чтобы пользователь видел, что агент жив и работает:

- **👀 «получил»** — ставится сразу при приёме сообщения (детерминированно, в poller'е), ещё до того, как агент начал думать.
- **👌 «готово»** — ставится на `Stop`-хуке, когда ход завершён.

Это заметно отзывчивее, чем «eyes-on-read» по факту чтения. Символы ✅/❌ Telegram **не** входят в whitelist реакций — используем 👀/👌.

## Уведомление о лимите подписки

Если ход, начатый сообщением из Telegram, упёрся в лимит подписки Claude, в чат приходит одно сообщение: какой это лимит и когда сброс, а прерванное сообщение получает 😴; после сброса сессия продолжает сама, а если за три минуты не продолжила, плагин выдаёт прерванные сообщения заново; после ответа ставится 👌. Время в сообщении показывается в поясе `TELEGRAM_LIMIT_TZ` (имя IANA, например `Europe/Moscow`), по умолчанию в поясе сервера. Работает через `scripts/limit-hook.sh`, который `session-exec.sh` из agent-architecture регистрирует при старте агента; только харнес Claude.

## Голос и медиа

- **Входящие voice/audio** скачиваются в inbox state-каталога и транскрибируются; агент получает текст. Расшифровку делает локальный сервис `voice-transcriber` (faster-whisper на этом же хосте, см. `voice-transcriber/` в монорепо); аудио во внешние сервисы не уходит. Без сервиса в сообщении короткая пометка «расшифровка недоступна».
- **Фото/документы/альбомы** буферизуются (`album-buffer.ts`) и передаются как вложения хода.
- Ответ голосом — опционально (TTS подключается на стороне агента).

## Локальный сервер Bot API (файлы до 2 ГБ)

Облачный Bot API режет отправку ботом на 50 МБ, а скачивание на 20 МБ. **Локальный** [`telegram-bot-api`](https://github.com/tdlib/telegram-bot-api) (режим `--local`) поднимает оба потолка до 2000 МБ. Канал поддерживает его через необязательную переменную; **если `TELEGRAM_API_ROOT` не задана, ничего не меняется** (облачный адрес, лимиты 50/20 МБ, те же ветки кода).

1. Получите `api_id` / `api_hash` на <https://my.telegram.org> (API development tools).
2. Соберите и запустите сервер на хосте агента, слушая только loopback:
   ```bash
   telegram-bot-api --local --api-id="$API_ID" --api-hash="$API_HASH" \
     --http-ip-address=127.0.0.1 --http-port=8081 \
     --dir=/var/lib/telegram-bot-api --temp-dir=/var/tmp/telegram-bot-api
   ```
   Запускайте как systemd-юнит от отдельного пользователя.
3. Токен бота привязан к одному серверу. **Перед переключением выведите бота из облака** (один раз; вернуться в облако с этим токеном потом нельзя ~10 минут): `curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/logOut"`. Вернуться назад: вызвать `close` у локального сервера и убрать переменную.
4. Доступ к файлам. В режиме `--local` `getFile` отдаёт **абсолютный путь** внутри `--dir` сервера (в нём подкаталог бота с именем из токена — не логируйте). Плагин работает от другого пользователя, поэтому сделайте `--dir` читаемым для пользователя агента (общая группа + `chmod 750`, либо оба под одним пользователем). Скачанное копируется в inbox агента (`0600`), так что каталог сервера периодически чистите.
5. Добавьте в `channel.env` (`new-agent.sh` их не пишет) и перезапустите агента:
   ```bash
   TELEGRAM_API_ROOT=http://127.0.0.1:8081
   TELEGRAM_API_LOCAL_DIR=/var/lib/telegram-bot-api
   ```

Правила (проверяются при старте через Zod, `src/telegram/local-api.ts`):

- `TELEGRAM_API_ROOT` — голый `http(s)://host[:port]`, без пути, query и логина. Простой `http` допустим **только для loopback** (`127.0.0.0/8`, `localhost`, `::1`): токен входит в каждый URL; для удалённого сервера нужен `https`. `api.telegram.org` отвергается. Пустое значение = не задано.
- `TELEGRAM_API_LOCAL_DIR` — абсолютный путь `--dir` сервера. Файл по пути из `getFile` читается с диска, только если его реальный путь (с раскрытыми симлинками) лежит внутри этого каталога; без переменной такой путь отклоняется. Относительный путь качается по HTTP с `${TELEGRAM_API_ROOT}/file/bot<token>/<path>`.
- При заданном корне: инструмент `reply` принимает файлы до 2000 МБ (описание инструмента меняется), у `download_attachment` нет потолка 20 МБ, а собственные таймауты fetch плагина действуют и на этот хост (30 минут на `getFile`/`send*`/скачивание файла: сервер сам скачивает/заливает файл до ответа). Лимит транскрибатора голоса (20 МБ) не меняется.
- Видео уходит документом (как и раньше): приходит файлом, а не встроенным плеером.
- Токен вычищается из ошибок и логов.

## Multichat

Один сервер маршрутизирует несколько чатов/тредов через пул сессий (`router/multichat-router.ts`, `router/tmux-session-pool.ts`). Включение и добавление своего `user_id` — `docs/01-what-is-this.md` и `examples/channel.env.example` (`TELEGRAM_ALLOWED_USER_IDS` / `TELEGRAM_ALLOWED_CHAT_IDS`).

### Личные сообщения: отдельная сессия на человека

Личка оператора всегда живёт в главной сессии. Личка любого другого разрешённого пользователя
идёт через multichat-роутер в отдельную сессию, ключ -- chat id этого человека (тот же путь
inbox/outbox, что у групп). Причина: прокси псевдонимизации хранит таблицу замен на сессию Claude,
и два человека в одном контексте могли бы увидеть восстановленные данные друг друга.

| Настройка (config.json / env) | Смысл |
|---|---|
| `operator_user_ids` / `TELEGRAM_OPERATOR_USER_IDS` (CSV) | Операторы. Не задано: `permission_relay.allowed_user_ids`. Пусто: маршрутизация как раньше. |
| `dm_routing` / `TELEGRAM_DM_ROUTING` | `main` (все в главную сессию, прежнее поведение) или `per_person`. Не задано: `per_person` только при включённом роутере. |

Условия для `per_person`: включён multichat, каждый человек описан в `chats/policy.yaml`
(`allowlist.users`, `allowlist.chats` и запись `chats.<его id>`, обычно `mode: private`).
Человек вне политики отбрасывается с предупреждением и в главную сессию не попадает.
OOB-команды (`/reset`, `/doctor`) и вердикты разрешений доступны только оператору. Без роутера
и при нескольких разрешённых людях плагин один раз пишет предупреждение при старте.

---

## Конфигурация

<details>
<summary>Переменные окружения, команды, детали установки и тесты</summary>

### Переменные окружения

Полный пример — [`examples/channel.env.example`](examples/channel.env.example). Кладётся в `/etc/labops-plugin/<agent>/channel.env` (`chmod 640`, `chown root:<service-user>`). Как получить токен и id — [`docs/telegram-setup.md`](docs/telegram-setup.md).

> [!WARNING]
> Секреты вне git: `channel.env` с `chmod 640` и `chown root:<service-user>`, не коммитится.

| Переменная | Назначение |
|---|---|
| `TELEGRAM_BOT_TOKEN` | токен от [@BotFather](https://t.me/BotFather) |
| `TELEGRAM_EXPECTED_BOT_ID` | числовая часть токена до `:` (anti-spoof) |
| `TELEGRAM_ALLOWED_USER_IDS` | CSV разрешённых user_id |
| `SUPPORT_FOLLOWUP_URL` / `SUPPORT_FOLLOWUP_TOKEN` | необязательный релей клиентов поддержки: приватные сообщения посторонних user_id уходят POST-ом (Bearer-токен) на этот эндпоинт вместо молчаливого дропа; агентская сессия на этом пути не запускается. Нужны обе переменные, иначе ветка выключена (`src/telegram/client-relay.ts`) |
| `SUPPORT_REPLY_URL` / `SUPPORT_REPLY_TOKEN` / `SUPPORT_REPLY_CHAT_ID` / `SUPPORT_REPLY_USER_IDS` | необязательные ответы клиентам без модели: оператор из списка отвечает (Reply) в этой группе на сообщение бота «Запрос в техподдержку #…» или «Продолжение диалога #…», бот показывает точный текст с кнопками «Отправить» / «Отмена», по кнопке — один POST (Bearer-токен). Только текст; работает на обоих харнесах и без multichat. Нужны все четыре корректные переменные, иначе выключено (`src/telegram/support-reply.ts`) |
| `TELEGRAM_COMMAND_MENU` | `off` — при каждом старте очищать меню команд «/» вместо регистрации (бот поддержки, в личку которого пишут клиенты); не задано — меню включено (`src/telegram/command-menu.ts`) |
| `TELEGRAM_ALLOWED_CHAT_IDS` | CSV разрешённых chat_id (группы — с `-100…`) |
| `TELEGRAM_WORKSPACE_ROOT` | корень workspace агента (где `CLAUDE.md`, `core/`, `.mcp.json`) |
| `TELEGRAM_API_ROOT` / `TELEGRAM_API_LOCAL_DIR` | необязательный локальный сервер Bot API (`--local`) и его каталог данных: файлы до 2000 МБ, см. [Локальный сервер Bot API](#локальный-сервер-bot-api-файлы-до-2-гб). Не заданы — облако, 50/20 МБ |
| `AGENT_ID` | идентификатор агента (маршрутизация в multi-agent + логи) |
| `TELEGRAM_STATE_DIR` | state агента: `bot.pid`, `config.json`, inbox, логи (изолируйте на агента) |
| `TELEGRAM_WEBHOOK_HOST` / `_PORT` | локальный хост/порт для Claude hooks (по агенту — свой порт, `6000+`) |
| `TELEGRAM_MEMORY_ENABLED` | писать turn'ы в `active/episodic.md` + verbose-jsonl |
| `TELEGRAM_MEMORY_WORKSPACE` / `_AGENT_LABEL` / `_SOURCE_TAG` | параметры записи памяти хода |

### Команды

- **Slash/OOB-команды** обрабатываются в `commands/oob.ts` (out-of-band управление каналом из чата).
- Прикладные команды агента (его навыки, роли) живут в его workspace (`CLAUDE.md`, скиллы) — это слой [`agent-architecture`](#часть-labops), а не канала.

### Установка

Требования: **Bun ≥ 1.3**, **Claude Code ≥ v2.1.80**, Linux/systemd (VPS) или macOS/launchd.

```bash
# Рекомендуется — единый корневой install.sh (в корне монорепозитория) ставит
# этот встроенный компонент за вас, а каждый агент линкуется на него:
bash install.sh

# Отдельно (вне монорепозитория): клонируйте ВНУТРЬ папки .claude
# вашего workspace — расположение критично, см. docs/02. <your-workspace> —
# там, где лежит CLAUDE.md этого агента (корень проекта или $HOME), а НЕ
# ~/.claude-lab/<agent>/ — это собственное соглашение agent-architecture.
git clone <this-repo> <your-workspace>/.claude/labops-tg-plugin
cd <your-workspace>/.claude/labops-tg-plugin
./install.sh
```

`install.sh` идемпотентен: ставит зависимости (`bun install`), регистрирует хуки Claude Code (`plugin/scripts/install-hooks.sh`), и **в конце прогоняет тесты репозитория** — установка считается успешной только при зелёных тестах.

Дальше:
- [`docs/telegram-setup.md`](docs/telegram-setup.md) — чек-лист настройки бота (токен, user_id, chat_id групп)
- [`docs/01-what-is-this.md`](docs/01-what-is-this.md) — концепция и архитектура
- [`docs/02-where-to-place-plugin.md`](docs/02-where-to-place-plugin.md) — **критично:** куда класть плагин
- [`docs/03-installation-linux.md`](docs/03-installation-linux.md) / [`docs/03-installation-macos.md`](docs/03-installation-macos.md)
- [`docs/05-troubleshooting.md`](docs/05-troubleshooting.md)
- [`docs/06-how-claude-loads-session.md`](docs/06-how-claude-loads-session.md) — где Claude ищет `settings.json` (частый источник «хук молча не сработал»)

### Тесты

```bash
# Функциональные тесты плагина (TypeScript/Bun)
cd plugin && bun test

# Тесты supervisor/webhook-listener/доков (Python)
python3 -m venv .venv && .venv/bin/pip install -r webhook-listener/requirements.txt pytest
.venv/bin/python -m pytest tests/ -q
```

`install.sh` выполняет их автоматически в конце установки.

</details>

---

## Безопасность

| Механизм | Что защищает |
|---|---|
| **Allowlist** `TELEGRAM_ALLOWED_USER_IDS` / `_CHAT_IDS` | боту отвечает только разрешённым |
| **Anti-spoof** `TELEGRAM_EXPECTED_BOT_ID` | сверка bot_id с токеном — чужой апдейт отбрасывается |
| **Redaction** (`safety/redact.ts`) | маскирование секретов/токенов в исходящих сообщениях |
| **HTML-валидатор** (`safety/html-validator.ts`) | только безопасный whitelist тегов в Telegram-HTML |
| **Rate-limit** (`safety/rate-limited-telegram-api.ts`) | соблюдение лимитов Telegram API без банов |
| **Секреты вне git** | `channel.env` с `chmod 640`, не коммитится |
| **Режим драйвера Codex** | MCP канала только на loopback, случайный Bearer на каждый старт; токены бота/webhook/голоса убраны из окружения Codex |

---

## Данные и приватность

Self-hosted by design: плагин работает на собственном сервере оператора, данные остаются на его инфраструктуре, никакой телеметрии и аналитики нет.

Внешние эндпоинты, которые реально используются:

| Эндпоинт | Назначение | Когда |
|---|---|---|
| `api.telegram.org` | Telegram Bot API — приём/отправка сообщений, загрузка вложений | Пока канал запущен |
| `TELEGRAM_API_ROOT` (например `127.0.0.1:8081`) | Локальный сервер Bot API вместо `api.telegram.org` | Только если переменная задана |
| `127.0.0.1:8310` (локальный `voice-transcriber`) | Транскрипция голоса (faster-whisper) | Только когда приходит голосовое и задан `VOICE_TRANSCRIBER_TOKEN`; хост не покидает |
| `127.0.0.1` (внутренний webhook) | Локальный IPC между хуками Claude Code и сервером канала (read-receipts, прогресс, ask-user) | Только локально — слушает loopback, наружу не публикуется |

> [!NOTE]
> Единственный исходящий трафик — в Telegram (и к тому провайдеру, которого настроит оператор, например для транскрипции голоса). Больше с хоста ничего не уходит.

Секреты лежат в `channel.env` (`chmod 640`, `chown root:<service-user>`) и никогда не коммитятся в git.

---

## Часть labops

labops — это три слоя: два встроены в монорепозиторий `labops-ai-assistant`, один внешний:

| Компонент | Роль | Зависимость |
|---|---|---|
| **tg-plugin** (этот · встроенный компонент, этот монорепозиторий) | Telegram-канал к живой сессии Claude Code | самодостаточен |
| [**labops-second-brain**](https://github.com/dediukhinpa/labops-second-brain) (внешний репозиторий) | общая память: Postgres+pgvector, MCP memory/memory_router/agent_router/tasks, слои памяти + доска задач | подключается к агенту по MCP |
| [**agent-architecture**](../agent-architecture) (встроенный компонент, этот монорепозиторий) | воркспейсы агентов, автостарт/watchdog, первый агент **Developer** + скилл создания агентов, голос | использует этот плагин и second-brain |

Этот плагин самодостаточен (можно поставить один Telegram-агент без общей памяти). Полная архитектура — собранная вместе с этим плагином в монорепозитории — в [`agent-architecture`](../agent-architecture).

> **Ставите монорепозиторий?** См. [Быстрый старт](#быстрый-старт) выше — единый
> корневой `bash install.sh` (в корне монорепозитория) ставит этот встроенный
> компонент за вас в рамках общей установки; он отрабатывает до создания первого
> агента, так что Telegram-канал уже готов, когда `new-agent.sh` его запросит.

---

## Лицензия

Проприетарная (Proprietary) — © 2026 LabOps.ai. Все права защищены. См. [LICENSE](./LICENSE).
