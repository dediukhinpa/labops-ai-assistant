---
name: resource-hygiene
description: Use when an agent should clean up after itself — free disk and RAM from ITS OWN throwaway (scratch files, old logs, dead browser temp profiles) WITHOUT touching the shared stack, memory, secrets, or live sessions. General and config-driven (`hygiene.env`); works for any agent, with or without a browser. Routine cleanup (`agent-tidy`) NEVER closes live browser sessions; closing sessions (`agent-sweep`) is a separate, explicit, user-authorized action.
---

# Гигиена ресурсов агента (resource-hygiene)

Агент должен убирать **за собой** — освобождать диск и RAM от своего разового мусора, НЕ трогая
общий стек, память, секреты и живые сессии. Скилл общий и конфиг-ориентированный; подходит
любому агенту (даже без браузера) и любой ситуации, не только подбору/egress.

## Главный принцип безопасности

Чистится **ТОЛЬКО** то, что доказуемо разовое и своё, и перечислено в `hygiene.env`. Никакого
«обойти `$HOME` и угадать мусор». Что не перечислено или похоже на стек/память/секреты — не
трогается. Старые и чужие сессии браузера рутинно **не чистятся**.

## Инструменты

- **`agent-tidy`** — рутинная безопасная уборка (запускать после задачи):
  1. удаляет **осиротевшие** `/tmp/agent-browser-chrome-*` — мёртвые профили без живого Chrome;
  2. чистит каталоги разового мусора `HYGIENE_SCRATCH_DIRS` **по возрасту** (сам каталог не удаляет);
  3. чистит свои логи `HYGIENE_LOG_DIRS` по возрасту;
  4. опц. (`HYGIENE_PURGE_CACHES=yes`, по умолчанию **выкл.**) — общие build-кэши (pip/npm);
  5. показывает живые браузерные сессии, которые **не** тронул.
  **`agent-tidy` НИКОГДА не закрывает живые сессии** и не трогает ничего вне явного конфига.

- **`agent-sweep --yes [session…]`** — закрывает лишние браузерные сессии, КРОМЕ защищённых
  (`HYGIENE_PROTECT_SESSIONS`). Это **не рутина**: в сессии может работать другой агент или это
  нужный залогиненный вход. Запускать **только по явному распоряжению пользователя** (поэтому
  требует флага `--yes`); можно указать конкретные имена сессий — тогда закроет только их.

## Что НИКОГДА не трогается

second-brain (vault/БД/`/opt`), pii-proxy, память агента (`core/`, `hot/`, `raw/`), `secrets/`,
`state/`, `.ssh`/`.gnupg`, конфиги, системные логи сервисов, git-remote/bundle, запущенные
сервисы и чужие процессы, защищённые и чужие живые сессии. Никаких слепых `rm -rf`, `pkill`,
`systemctl stop`, `drop_caches`. `agent-tidy` дополнительно проверяет каждый каталог из конфига:
он обязан быть строго под `$HOME`, не равен `$HOME`, и не содержать сегментов стека/секретов —
иначе каталог пропускается с предупреждением.

## Правило для агента (внести в AGENTS/скиллы)

- После задачи — `agent-tidy` (безопасно, сессии не трогает).
- Разовое клади в scratch-каталог (`HYGIENE_SCRATCH_DIRS`), а не вразнобой по `$HOME` — тогда
  уборка его подхватит по возрасту.
- Браузерные сессии сам не закрывай. Закрыть старую/чужую — **только когда пользователь прямо
  попросил** (`agent-sweep --yes`).

## Установка

Заполнить `hygiene.env` (см. `hygiene.env.example`) и запустить `setup-hygiene.sh` — он поставит
`agent-tidy`/`agent-sweep` в `~/.local/bin`, положит конфиг и создаст scratch-каталог.
Защищённые сессии (напр. egress-сеанс скилла `egress-browser`) впиши в `HYGIENE_PROTECT_SESSIONS`.
