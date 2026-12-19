# Hachinosu

[Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [Changes](CHANGELOG.md) · [Agent and rule evaluations](evals/contracts.json)

**59 skills · 187 scenarios · 15 specialist roles + worker · 22 rule documents.** [Browse skills](skills/README.md) · [Evaluation catalog](EVAL_CATALOG.md) · [Agent guide](AGENTS.md) · [Reuse notes](THIRD_PARTY.md).

Для начала откройте нужный проект в ассистенте и опишите задачу. Если ассистент не подхватил правила, укажите AGENTS.md. Загружайте только подходящие документы. Для проверки интерфейса используйте domains/frontend.md и domains/motion.md. Для ревью изменений откройте skills/review/SKILL.md. Сценарии описывают критерии приёмки, факт успешного прогона записывается отдельно.

[Открыть руководство](GUIDE.html) · [Контракты](domains/README.md)

Set up a project with an agent guide, review roles, repeatable checks and a local run report. PowerShell 7, Git and Python 3.11+ are required. No hosted account is needed for the checks.

## Start in a new checkout

```powershell
pwsh -NoProfile -File tools/hachi.ps1 verify
pwsh -NoProfile -File tools/hachi.ps1 init ../example-app
pwsh -NoProfile -File ../example-app/hooks/verify.ps1
```

Open the new project's agent guide and replace the example task. Run the same check after each change. Run checks locally using verify.ps1. The starter includes a smoke test to replace with a test of your product.

See [usage](USAGE.md) and the [case catalog](EVAL_CATALOG.md). Rules and cases are in Russian. Scripts use only the Python standard library. The local reader is generated from Markdown. Open it only on a trusted checkout. Leave private notes in ignored directories.

## По-русски

Запустите три команды выше в корне полученного каталога. Первая проверит файлы, вторая создаст проект в новой папке, третья проверит созданный проект. Для работы в команде храните код и общие правила в Git. Цели, входные данные и журналы оставляйте локально. Перед первой публикацией проверьте состав коммита.
