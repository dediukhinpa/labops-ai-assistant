# Перевод роя между харнесами (switch-harness)

Как перевести **весь рой** агентов с Claude Code на Codex CLI или обратно **одной командой**,
сохранив настройки, память и идентичность. Это та «отдельная процедура», на которую ссылается
`harness_set_swarm` (установщик менять харнес существующего роя отказывается — см.
[codex-harness.md](codex-harness.md)).

Харнес роя хранится в `~/.claude-lab/shared/swarm.env` (`HARNESS=claude|codex`). Отдельному
агенту можно задать свой — см. «Один агент».

## Команда

```bash
bash orchestration/switch-harness.sh codex           # перевести рой на Codex (ChatGPT)
bash orchestration/switch-harness.sh claude          # перевести рой на Claude Code
bash orchestration/switch-harness.sh codex --dry-run # показать план, ничего не меняя
```

Запускать **от пользователя агентов** (у него лаборатория и `swarm.env`), не от root.

### Один агент

```bash
bash orchestration/switch-harness.sh codex --agent <id> --dry-run
bash orchestration/switch-harness.sh codex --agent <id>
bash orchestration/switch-harness.sh claude --agent <id>   # вернуть
```

Бэкап, остановка, конвертация, запуск и откат касаются только этого агента, остальных не
останавливаем. Исключение — общий сервис маскирования: шаг `pii-setup.sh host` один на хост.
В `swarm.env` пишется строка `HARNESS_AGENT_<ID>` (заглавными, `-` → `_`), она сильнее
`HARNESS`. При возврате к харнесу роя строка убирается. Пока такая строка есть, перевод всего
роя отказывает: сначала верните агента через `--agent`.

Отдельный webhook-listener (`tg-plugin/webhook-listener`) читает ту же строку по имени папки
агента, но только при старте: после перевода такого агента listener нужно перезапустить.

Переменные: `PRIMARY_MODEL=<модель>` (умолчание — дефолт целевого харнеса: `sonnet` для claude,
`gpt-6.2-sol` для codex), `SKIP_LOGIN=1` (подписка уже готова).

## Что делает (всё внутри одной команды, без ручных доп. настроек)

1. **Бэкап** `swarm.env`, общего входа `shared/codex` и воркспейсов всех агентов →
   `shared/backups/harness-switch-<из>-to-<в>-<время>/` (для отката).
2. **Доустановка рантайма** целевого харнеса, если его нет (при codex→claude бинаря Claude Code
   и его окружения может не быть, и наоборот) — переиспользует шаги зависимостей `install.sh`.
3. **Встроенный вход** в целевую подписку (не отдельной командой): codex — `codex login
   --device-auth` в `shared/codex`; claude — интерактивный `/login`. Пропускается, если уже
   залогинено. Код/подтверждение оператор вводит один раз здесь же (headless-токены для
   агентского трафика запрещены правилом репо).
4. Для **codex** — общий сервис маскирования (`pii-setup.sh host`). Прокси каждого агента
   (`pii-setup.sh agent <id>`) настраиваются после шага 6: скрипт берёт харнес из `swarm.env`, и
   до флипа прописал бы upstream `api.anthropic.com` и включил бы прокси ещё работающим на claude
   агентам. Env-файл прокси, оставшийся от claude, переводится на `chatgpt.com` (свой адрес
   оператора не меняется), прокси перезапускается.
5. **Пауза роя и остановка** процессов текущим стоппером (codex: `codex_stop_driver` +
   app-server; claude: `tmux kill-session` + добивание bun). Маркеры `agent_stop_mark`, чтобы
   watchdog не перезапускал во время свопа.
6. **Флип** `swarm.env` на целевой харнес (`harness_switch_swarm`).
7. **Конвертация каждого агента** (`lib/harness-convert.sh`) — после флипа рендерит файлы
   целевого харнеса поверх существующего воркспейса штатным `agent-template/install.sh`
   (`harness_render_agent`): `fill_template` — skip-if-exists, поэтому память/канал/`agent.env`/
   bearer и уже посеянную идентичность он сохраняет, создаются только недостающие файлы целевого
   харнеса. Перед этим **пред-посев идентичности** (`harness_preseed_identity`), чтобы «душа»
   сохранилась побайтно (а не перерендерилась из шаблона):
   - claude→codex: `codex_workspace.py identity` из существующего `CLAUDE.md` → `AGENTS.src.md`;
   - codex→claude: `codex_workspace.py identity --reverse --channel-span <N>` из `AGENTS.src.md`
     → `CLAUDE.md` (`N` = число `## `-секций в `templates/codex/channel-section.md`).
   Доки памяти (`core/AGENTS.md`, `USER.md`, `rules.md`, `TOOLS.md`) при переходе на claude
   правятся на месте (`harness_reverse_adapt_core` → `adapt --reverse`); в сторону codex их
   адаптирует сам установщик. Упоминания путей/подагентов, без потери содержимого.
   На codex вход агента привязывается ссылками к общему `shared/codex` (`codex_link_shared_auth`).
   Свой раздел о канале в `CLAUDE.md` должен начинаться с заголовка
   `## Talking to the operator (channel)` (дальше текст любой): иначе конвертер его не найдёт и
   остановит перевод ещё до остановки агентов.
8. **Переподъём агентов на новый харнес** и проверка готовности (webhook-порт, auth-state,
   health). Делается **без sudo** (у пользователя-агента его может не быть на `systemctl`):
   стоп — `stop-agent.sh` (ставит `agent_stop_mark`, снимает сессию/драйвер/канал); «рестарт» —
   `SIGHUP` работающему watchdog: тот делает `exec` самого себя (тот же PID — рестарт юнита не
   нужен), перечитывает `swarm.env` и поднимает агента уже в новом рантайме (см. `on_hup` в
   `watchdog.sh`). При сбое — **автоматический откат** из бэкапа (воркспейсы + `swarm.env` +
   прокси). Заменённые папки остаются в `<бэкап>/replaced-<агент>`; из них же возвращаются
   `node_modules` (в том числе симлинк у плагина) и `.git`, которых в архиве нет.

**Отключённые агенты** (юнит `disabled`, watchdog не запущен) конвертируются вместе с роем, но
не останавливаются и не запускаются: при включении такой агент сразу стартует на новом харнесе.

## Что сохраняется, что меняется

| Сохраняется как есть (харнес-агностично) | Регенерируется под целевой харнес |
|---|---|
| `core/` (вся память: USER.md, decisions, preferences, episodic, pre-compact, archived) | идентичность: `CLAUDE.md` ⇄ `AGENTS.src.md` (+ собранный `AGENTS.md`) — тело «души» сохраняется, меняется раздел о канале |
| `tools/TOOLS.md`, `agent.env` (bearer, scopes, URL мозга) | модель/MCP: `settings.json`+`.mcp.json` ⇄ `.codex/config.toml` |
| `channel.env` (бот-токен, id операторов, порт) | глобальные правила: на codex копируются из `~/.claude/{CLAUDE.md,rules/}` в `.codex/{AGENTS.md,rules/}` (нет своих — шаблон) |
| секреты `shared/secrets/` | symlink `.agents/skills` (codex), `.codex/` home (700) + вход `shared/codex` |

**Агент без общей памяти** (в `.mcp.json` нет серверов `second_brain*`) и на codex остаётся без
неё: в `config.toml` этих серверов нет, новые скрипты, хуки, `AGENT_ROUTER.md` и
`SECONDBRAIN_WRITE_RULES.md` ему не добавляются (иначе сам запустился бы task-poller).
Исключение — `scripts/codex_workspace.py`, без него драйвер не соберёт инструкцию.

## Неустранимые ограничения

- **Непрерывность диалога не переносится.** Треды Codex (`.codex/`) и сессия Claude в tmux —
  харнес-специфичны; после перехода агент стартует свежей сессией. Память в `core/` цела,
  агент «вспомнит» её через recall. Миграции истории диалога нет.
- **Код входа оператор вводит один раз** (внутри команды) — это учётные данные подписки.

## Статус реализации

Строится поэтапно (ветка `feature/switch-harness`):

- [x] `harness_switch_swarm` — флип `swarm.env` в обход guard'а (+юнит-тесты).
- [x] Скелет `switch-harness.sh` — аргументы, резолв ростера, бэкап, `--dry-run`, конвейер с
      «safe-stop» (недостроенная команда делает бэкап и не трогает рой) (+юнит-тесты).
- [x] Обратимость идентичности в `codex_workspace.py` (`identity/adapt --reverse`, span-aware
      подмена раздела канала) — round-trip claude→codex→claude побайтный (+юнит-тесты).
- [x] Конвертация воркспейса (`lib/harness-convert.sh`: пред-посев идентичности из «души» +
      `harness_render_agent` поверх штатного установщика skip-if-exists + обратная адаптация
      памяти на claude) — юнит + сквозной интеграционный тест claude→codex (память и ручные
      правки идентичности сохраняются).
- [x] Доустановка рантайма целевого харнеса (`ensure_runtime`: `codex_install_pinned` /
      официальный установщик claude под `~/.local`, без root) + встроенный вход (`ensure_login`:
      codex `login --device-auth`, claude `/login` в tmux, со skip-if-logged-in) + pii-proxy
      (`ensure_pii`: `pii-setup.sh host` + `agent <id>`). Knob'ы: `SKIP_RUNTIME_INSTALL`,
      `SKIP_LOGIN`, `SKIP_PII_PROXY`.
- [x] Пауза/стоп → флип → конвертация → рестарт с **автоматическим откатом** из бэкапа при любом
      сбое после точки невозврата (`stop_all`/`flip_swarm`/`convert_all`/`restart_all`/`rollback`).
      Управление агентом — **без sudo**: стоп через `stop-agent.sh`, «рестарт» через `SIGHUP`
      работающему watchdog (он делает `exec` себя, перечитывает харнес — `agent_ctl`/
      `agent_reexec_watchdog`; `on_hup` в `watchdog.sh`); тест-хук `SWITCH_UNITCTL` подменяет оба
      шага. Под юнит-тестами: полный мок-прогон + откат, реальный путь без watchdog → откат,
      SIGHUP-реэксек watchdog (тот же PID, снятый маркер = доказанный re-exec).
      Живой e2e на HRV прогонялся 25.11.26 (переход/прокси/`/harness`, всё откачено); на HRV агент
      под **системным** юнитом без sudo — ровно тот случай, ради которого сделан путь через watchdog.
- [x] Скилл-враппер `skills/switch-harness/` (инструктирует запустить скрипт, сперва `--dry-run`)
      и TG-команда `/harness` (в `tg-plugin` `commands/oob.ts`: **отчёт о текущем харнесе +
      как переключить**, не исполняет — переключение убило бы сессию плагина и может требовать
      интерактивного входа; текущий харнес берётся из `codexHarness()`). Оба под тестами.
