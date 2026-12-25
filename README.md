<p align="center">
  <img src="docs/assets/banner.svg" alt="Hachinosu — DRAFT PLACEHOLDER" width="100%">
</p>
<p align="center">
  <img src="docs/assets/logo.svg" alt="Пчела-капитан — DRAFT PLACEHOLDER" width="160">
</p>

# Hachinosu 蜂の巣

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changes](CHANGELOG.md) · [Agent and rule evaluations](evals/contracts.json)

**60 skills · 60 eval sets · 15 specialist roles + worker · 22 rule documents.** [Browse skills](skills/README.md) · [Evaluation catalog](EVAL_CATALOG.md) · [Agent guide](AGENTS.md) · [Reuse notes](THIRD_PARTY.md).

Hachinosu — домашний харнесс для ИИ-агентов: один канон правил, скиллов, ролей и знаний плюс машинная проверка. Откройте папку как корень в OpenCode, Claude Code, Codex или другом агенте — он прочитает `AGENTS.md`, затем `rules\` и `wiki\`, и будет работать по общим правилам. Новые проекты создаются командой `hachi init`.

Всё проверяется локально: Python 3.11+ и PowerShell 7, без облака и аккаунтов.

## Зачем

Общие правила, скиллы и знания обычно дублируются в каждый проект или теряются в глобальной папке. Hachinosu собирает их в одном месте:

- один канон правил и одна база знаний вместо копий по репозиториям;
- контекст — дефицитный ресурс: состояние живёт в файлах, а не только в истории чата;
- «готово» говорит машина: тесты, гейт и фактические exit code, а не самооценка модели;
- большая работа режется на маленькие контракты с проверяемыми тестами;
- внешние платные модели не требуются и не вызываются.

## Быстрый старт

```powershell
# опционально: глобальная команда hachi из любого каталога
pwsh -NoProfile -File tools/install-hachi.ps1
pwsh -NoProfile -File tools/install-hachi.ps1 -Apply

# проверка репозитория
pwsh -NoProfile -File tools/hachi.ps1 verify

# новый проект из шаблона
pwsh -NoProfile -File tools/hachi.ps1 init ../example-app
pwsh -NoProfile -File ../example-app/hooks/verify.ps1
```

Либо в корне в PowerShell:

```powershell
. .\activate.ps1
hachi verify
hachi init ../example-app
```

`install.ps1` (отдельно) устанавливает скиллы в профили агентов через junction/символические ссылки; по умолчанию это dry-run, запись только с `-Apply`.

## Команды

```powershell
hachi help                 # полный список команд
hachi verify               # гейт: ссылки, индекс, junction'ы, тесты, каталог evals, следы
hachi verify --json        # то же, только JSON-отчёт в stdout
hachi verify --affected    # только затронутые тесты (tools\affected.py) + дешёвые проверки
hachi frontier-brief       # компактный бриф для ревью фронтир-моделью (state\audits\frontier-review-brief.md)
hachi check --tier 0 --base HEAD --json  # tier runner из tiers.toml (affected-тесты)
hachi test                 # unittest без зависимостей
hachi context session.json  # /context-инспекция OpenCode export (--json, --write-transcript out)
hachi skill verify --json  # skills.lock.json: lock/verify/approve/revoke/status (карантин по SHA-256)
hachi task validate contract.json  # схемы task/evidence и pinned test gate (validate/evidence/run)
hachi new my-store        # новый проект в projects/my-store
hachi init <dir> [core|full|minimal]
hachi pack [risks.json]    # план состава проекта без записи
hachi agents               # агенты Orca и последние следы
hachi agents console       # read-only TUI: perpetual, Orca, OpenCode, модели, queue, gate, checkpoints
hachi agents console --once --width 110
hachi agents console --json
hachi models update        # models.dev + OpenRouter free-only + локальный Basalt
hachi perpetual status     # heartbeat/perpetual-раунды
hachi perpetual run --rounds 6 --delay 0
hachi perpetual daemon     # фоновый цикл; остановить: hachi perpetual stop
hachi perpetual dashboard  # local/perpetual-quality.html
```

`hachi verify --json` печатает в stdout только JSON: `{schema: 1, mode: "full|affected", reason, changed_files: [...], checks: [{id, status: "ok|fail|skip", exit_code, elapsed_ms, detail}], summary: {ok, failed, skipped}}`. `--affected` выбирает тестовые модули через `tools\affected.py` (git diff + untracked); без git, без изменений или при неразрешённой зависимости выполняется полный прогон, причина — в `reason`. Текстовый вывод по умолчанию (`verify: OK` / `verify: FAIL (N)`) и коды выхода сохранены.

`hachi agents console` только читает данные: не вызывает модели, не запускает агентов и не меняет проект. Он показывает счётчики perpetual-цикла, очередь claims, task gate, compaction checkpoints, Orca, настроенных агентов OpenCode, free-only каталог OpenRouter, локальные Basalt-модели и сессии OpenCode по всем папкам, если CLI отдаёт `/api/session`.

## Компакция, очередь и test gate

- `tools/compaction.py` сохраняет детерминированный checkpoint в новый каталог: защищённые файлы (существующие `AGENTS.md` и/или `CLAUDE.md`) фиксируются по SHA-256, cut point — только на границе сообщений (пара tool call/result не разрезается), tool output по умолчанию redacted, исходный export не изменяется.
- `tools/opencode-checkpoint/index.js` — проектный OpenCode V2 plugin (hook `compaction`): перед сводкой сохраняет checkpoint и добавляет в system-инструкции точные идентификаторы и путь к checkpoint; при ошибке не мешает штатной компакции. Подключение в своём проекте: `"plugins": ["./tools/opencode-checkpoint"]` в `opencode.json`.
- `tools/transcript_queue.py` строит идемпотентную очередь claims из timestamped Markdown; claim остаётся `needs_review` до явного контракта.
- `tools/task_gate.py` проверяет контракт (`free_only: true`, `budget.usd = 0`, allowlisted-тесты из `tests\`, SHA-256 тестов) и запускает только эти тесты. `done` выставляется только после фактического `gate=ok`.
- `tools/perpetual.py` — ограниченный perpetual-цикл качества с полосами claims/counts/backlog/transcripts/queue/reviewer; авто-dispatch моделей и планировщик не включены.

## Безопасность скиллов

`tools/skills_security.py` (через `skills-check.py --strict`) проверяет все файлы скилла целиком: строгий UTF-8, запрет `.pyc`/бинарников/архивов вне allowlist, `__pycache__`, скрытых файлов, symlink/junction, whitespace-inflation, zero-width/bidi и внешних fetch-инструкций; ZIP-контейнеры `.docx/.pptx/.xlsx` проверяются на исполняемые вложения. `approval-scan.py --untrusted` игнорирует inline allow-комментарии в недоверенных скиллах и читает UTF-16. `hachi verify` запускает проверки до создания junction-ссылок.

## Что внутри

```
AGENTS.md      карта для агента
rules\         жёсткие правила дома
agents\        роли агентов (15 + worker)
skills\        скиллы и eval-наборы (60)
wiki\          база знаний
domains\       карточки предметных областей: frontend, backend, motion, film, devops, ai, performance
tools\         hachi.ps1, perpetual.py, compaction.py, task_gate.py, transcript_queue.py, opencode-checkpoint\
tests\         тесты кода (unittest)
templates\     стартовый шаблон проекта и шаблон контракта задачи
USAGE.md       дополнительные заметки по использованию
GUIDE.html     справочник команд
```

## Проверка и публикация

```powershell
pwsh -NoProfile -File hooks/verify.ps1
python -B -m unittest discover -s tests -v
```

Публичный пакет собирается из явного allowlist в исходном checkout командой `hachi export <новая-папка>` (в публичном пакете этой команды нет) и не содержит `inbox\`, `state\`, `local\`, `projects\`, `archive\`, `references\`, `reading\` и локальных настроек. Домашний репозиторий — канон; локальные журналы и цели не публикуются.

## По-русски

Откройте полученный каталог в агенте и опишите задачу. Если агент не подхватил правила, укажите `AGENTS.md`. Для проверки интерфейса используйте `domains/frontend.md` и `domains/motion.md`, для ревью — `skills/review/SKILL.md`. Сценарии eval описывают критерии приёмки; факт успешного прогона записывается отдельно. Правила и кейсы написаны по-русски, скрипты используют только стандартную библиотеку Python.
