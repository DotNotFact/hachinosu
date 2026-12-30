# Реестр скиллов и формат evals

У каждого скилла в `skills\` есть свой eval-набор `skills\<имя>\evals.md`. Текущее количество сценариев показывает сгенерированный `EVAL_CATALOG.md`. Наличие сценария не доказывает его успешное прохождение.
Формат ниже обязателен для всех навыков.

## Границы применения

Команда `hachi skills review` показывает описание навыка и границу применения. В skills/boundaries.json хранятся дополнительные пояснения для CLI, отдельно от нативных промптов. Команда `python tools/skills-check.py --strict` проверяет полный каталог. Добавьте `--native` для отдельного аудита исходных описаний без пояснений. Наличие текста не доказывает правильность выбора моделью.

## Формат evals.md (единый для всех скиллов)

Один файл `evals.md` в папке скилла (не каталог `evals\`). Структура:

1. **Кейсы (3–5)**, каждый в формате:

   ```
   ### Кейс N: <короткое имя>
   **prompt:** <реалистичная задача владельца, без выдуманных фактов - опора на SKILL.md и знания пакета>
   **expected (чек-лист признаков правильного ответа):**
   - [ ] ...
   **fail-признаки:**
   - ...
   ```

   Типы кейсов: явный вызов, неявный сценарий, шумный реалистичный, негативный контроль (скилл НЕ должен срабатывать) — где уместно.
2. **Секция «Приёмка: не хуже и строго лучше»** — критерий прогона до/после изменения скилла:
   - прогон набора ДО правки и ПОСЛЕ, 3–5 попыток на кейс, результат — доля («2/3»);
   - правка засчитывается, только если ни один кейс не ухудшился и хотя бы один строго улучшился; «лучше здесь, хуже там» — отказ;
   - негативный контроль: срабатывание скилла на негативном кейсе = провал в обеих версиях.

Правила ведения:
- Проверяй сценарии по `SKILL.md` и приложенным материалам. Не приписывай навыку отсутствующие функции.
- Каждый ручной фикс поведения скилла добавляется в набор как новый кейс (расширяй от реальных ошибок).
- Новый скилл без `evals.md` не добавляется: строка в реестр ниже + файл в том же коммите.

## Манифест ресурсов (необязательный frontmatter)

Скилл может объявить свои файлы в frontmatter `SKILL.md`:

```
---
name: example
description: ...
resources: [reference.md, scripts/<example>.py]
provenance: перенесён из <источник>
---
```

- `resources` - только существующие файлы внутри папки скилла. Проверка: `python tools\skills-check.py` (входит в гейт: ошибки валят, отсутствие манифеста - WARN, миграция постепенная).
- `provenance` - откуда скилл (реестр переноса: `skills-registry.md`).
- Манифест описывает, что скилл несёт; синхронизация и установка не сносят немаркированное.
- Анти-триггер - в `description` («Не использовать для ...»), а не отдельным полем.

## Реестр (60 скиллов)

| Скилл | Описание | Evals |
|---|---|---|
| `budget` | Потолки задачи (токены/время/деньги) с резервом до вызова | `skills\budget\evals.md` |
| `claims-check` | Проверка утверждений (пути, файл:строка) в Markdown перед сдачей | `skills\claims-check\evals.md` |
| `context-budget` | Управление контекстом: умная зона ~100K, компакция, субагенты, состояние на диск | `skills\context-budget\evals.md` |
| `eval-runner` | Как гонять eval-набор: промпты, трейсы, грейдеры, приёмка | `skills\eval-runner\evals.md` |
| `evidence-first` | Ранжирование доказательств: факт vs уверенность | `skills\evidence-first\evals.md` |
| `handoff` | Handoff-заметка для следующей сессии | `skills\handoff\evals.md` |
| `issue-first` | Задача живёт в issue, а не во втором списке | `skills\issue-first\evals.md` |
| `local-models-adapter` | Выбор провайдера/движка, адаптеры LoRA/QLoRA: метрика, данные, приёмка | `skills\local-models-adapter\evals.md` |
| `merge-queue-captain` | Очередь слияния, слои CI, разбор красного | `skills\merge-queue-captain\evals.md` |
| `motion-craft-lite` | Лёгкий моушн-чеклист: стоп-кадр, числа, звук, SBS | `skills\motion-craft-lite\evals.md` |
| `ui-motion` | Микроинтеракции UI: аудит, токены движения, прерываемость, reduced-motion | `skills\ui-motion\evals.md` |
| `prompt-hygiene` | Гигиена промптов: без персон и КАПСА, узкие инструменты | `skills\prompt-hygiene\evals.md` |
| `proof-of-work` | Формат ответа с доказательством вместо «готово» | `skills\proof-of-work\evals.md` |
| `repo-navigator` | Навигация по незнакомому репозиторию без выдумывания | `skills\repo-navigator\evals.md` |
| `review` | Враждебное ревью по рубрике с доказательствами | `skills\review\evals.md` |
| `rust-testing` | Тесты Rust-крейтов: unit, integration, headless UI, property-based, E2E | `skills\rust-testing\evals.md` |
| `security-sandbox` | Права и песочница агентов: наименьшие права, секреты, чужой контент | `skills\security-sandbox\evals.md` |
| `uix-consistency` | Сверка UI с эталонами дизайна и между проектами | `skills\uix-consistency\evals.md` |
| `wiki-linker` | База знаний без дублей: один факт — одно место, ссылки, источники | `skills\wiki-linker\evals.md` |
| `code-review-excellence` | Ревью кода: качество, безопасность, тестирование | `skills\code-review-excellence\evals.md` |
| `deep-research` | Глубокий ресёрч: несколько раундов поиска по множеству источников | `skills\deep-research\evals.md` |
| `diagram-design` | Дизайн диаграмм: экспорт в PNG/SVG/PDF, проверка рендера | `skills\diagram-design\evals.md` |
| `doc-coauthoring` | Совместное написание документов с владельцем | `skills\doc-coauthoring\evals.md` |
| `docx` | Word-документы: создание, чтение, правки, валидация | `skills\docx\evals.md` |
| `frontend-design` | Визуальный дизайн UI без шаблонных дефолтов | `skills\frontend-design\evals.md` |
| `grill-me` | Интервью владельца по одному вопросу до однозначного плана | `skills\grill-me\evals.md` |
| `harness-builder` | Сборка агентного харнеса с нуля | `skills\harness-builder\evals.md` |
| `harness-interview` | Интервью для проектирования харнеса | `skills\harness-interview\evals.md` |
| `mcp-builder` | Сборка MCP-серверов | `skills\mcp-builder\evals.md` |
| `pdf` | PDF: чтение, создание, извлечение | `skills\pdf\evals.md` |
| `pptx` | PowerPoint-презентации: создание и правки | `skills\pptx\evals.md` |
| `rust-best-practices` | Идиоматичный Rust: владение, ошибки, тесты, документация | `skills\rust-best-practices\evals.md` |
| `security-audit` | Аудит безопасности: изоляция данных и жизненный цикл | `skills\security-audit\evals.md` |
| `skill-creator` | Создание и улучшение скиллов, eval-наборы | `skills\skill-creator\evals.md` |
| `test-authoring` | Тестирование: unit, integration, E2E, покрытие | `skills\test-authoring\evals.md` |
| `vercel-react-best-practices` | Лучшие практики React/Next.js (Vercel) | `skills\vercel-react-best-practices\evals.md` |
| `web-design-guidelines` | Ревью UI по Web Interface Guidelines | `skills\web-design-guidelines\evals.md` |
| `webapp-testing` | Тестирование веб-приложений (Playwright) | `skills\webapp-testing\evals.md` |
| `xlsx` | Таблицы Excel: чтение, создание, правки | `skills\xlsx\evals.md` |
| `ab-testing` | When the user wants to plan, run, or read A/B tests, or asks a judgement call on one: is the result real, can… | `skills\ab-testing\evals.md` |
| `anydesign` | Extract the design of a screenshot, website URL or Figma file into a design.md with tokens, components,… | `skills\anydesign\evals.md` |
| `codebase-design` | Shared vocabulary for designing deep modules. Use when the user wants to design or improve a module's… | `skills\codebase-design\evals.md` |
| `copywriting` | When the user wants to write or rewrite page copy (homepage, landing, pricing, feature), or asks which… | `skills\copywriting\evals.md` |
| `cro` | When the user wants more conversions from a page or form, or asks why a page isn't converting, what to change… | `skills\cro\evals.md` |
| `diagnosing-bugs` | Diagnosis loop for hard bugs and performance regressions. Use when the user says "diagnose"/"debug this", or… | `skills\diagnosing-bugs\evals.md` |
| `domain-modeling` | Build and sharpen a project's domain model. Use when discussing codebase terminology, writing or editing a… | `skills\domain-modeling\evals.md` |
| `grill-with-docs` | A relentless interview to sharpen a plan or design, which also creates docs (ADR's and glossary) as we go. | `skills\grill-with-docs\evals.md` |
| `grilling` | Grill the user relentlessly about a plan, decision, or idea. Use when the user wants to stress-test their… | `skills\grilling\evals.md` |
| `improve-codebase-architecture` | Scan a codebase for deepening opportunities, present them as a visual HTML report, then grill through… | `skills\improve-codebase-architecture\evals.md` |
| `pr` | Use when writing a PR body. | `skills\pr\evals.md` |
| `prototype` | Build a throwaway prototype to answer a design question. Use when the user wants to sanity-check whether a… | `skills\prototype\evals.md` |
| `schema` | When the user wants to add, fix, or validate schema markup (JSON-LD), or asks which type fits a page or… | `skills\schema\evals.md` |
| `seo-audit` | When the user wants to audit or diagnose SEO, or asks why traffic dropped, a page won't rank, or whether a… | `skills\seo-audit\evals.md` |
| `theme-factory` | Toolkit for styling artifacts with a theme. These artifacts can be slides, docs, reportings, HTML landing… | `skills\theme-factory\evals.md` |
| `to-spec` | Turn the current conversation into a spec and publish it to the project issue tracker: no interview, just… | `skills\to-spec\evals.md` |
| `to-tickets` | Break a plan, spec, or the current conversation into a set of tracer-bullet tickets, each declaring its… | `skills\to-tickets\evals.md` |
| `using-git-worktrees` | Use when starting feature work that needs isolation from current workspace or before executing implementation… | `skills\using-git-worktrees\evals.md` |
| `verification-before-completion` | Use when about to claim work is complete, fixed, or passing, before committing or creating PRs - requires… | `skills\verification-before-completion\evals.md` |
| `wayfinder` | Plan a huge chunk of work (more than one agent session can hold) as a shared map of decision tickets on your… | `skills\wayfinder\evals.md` |
| `writing-for-agents` | Writing documents for agents. Use when creating or editing skills, or modifying AGENTS.md or CLAUDE.md. | `skills\writing-for-agents\evals.md` |

См. EVAL_CATALOG.md и agents/eval-critic.md.
