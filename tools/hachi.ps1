# hachi.ps1 - единый вход Hachinosu: verify, index, skills, init, version, help.
# Запуск: pwsh -NoProfile -File tools\hachi.ps1 <команда> [аргумент]
param(
    [Parameter(Position = 0)][string]$Command = 'help',
    [Parameter(Position = 1)][string]$Target,
    [Parameter(Position = 2,ValueFromRemainingArguments)][string[]]$Extra
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
if ($Extra -and $Command -notin 'pipeline','orchestrate','domain','new','init','update','rollback','perpetual','agents','harness-audit','arch-lint','harness-profile','check','context','skill','task','verify','frontier-brief','junk') { throw 'Unexpected arguments' }
$root = Split-Path $PSScriptRoot -Parent
$env:PYTHONUTF8 = '1'

function Get-LoopFlag {
    # One switch for all linked worktrees, including the scheduler's checkout.
    $base = $root
    if (Test-Path -LiteralPath (Join-Path $root '.git') -PathType Leaf) {
        $common = git -C $root rev-parse --path-format=absolute --git-common-dir
        if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $common)) { throw 'Cannot locate main checkout' }
        $base = Split-Path $common -Parent
    }
    Join-Path $base 'local/loop.on'
}

function Get-Python {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $py -or $py -like '*WindowsApps*') { $py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
    if (-not $py) { throw 'python не найден в PATH' }
    $py
}

function Update-Index {
    & (Get-Python) "$root\scripts\index.py" $root "$root\index.html" projects | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "index.py завершился с кодом $LASTEXITCODE" }
}

function Update-Links {
    & pwsh -NoProfile -File "$root\scripts\skills-link.ps1" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "skills-link.ps1 завершился с кодом $LASTEXITCODE" }
}

switch ($Command.ToLower()) {
    'orchestrate' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/orchestrate.py" @options @Extra
        exit $LASTEXITCODE
    }
    { $_ -in 'new','pack','plan','freshness','update','rollback' } {
        $options = @($Command.ToLower())
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/workspace.py" @options @Extra
        exit $LASTEXITCODE
    }
    'domain' {
        $params = @()
        if ($Target) { $params += $Target }
        & (Get-Python) -B -X utf8 "$root/domains/check.py" @params @Extra
        exit $LASTEXITCODE
    }
    'feedback' {
        & (Get-Python) -B -X utf8 "$root/tools/feedback.py"
        exit $LASTEXITCODE
    }
    'verify' {
        $verifyArgs = @()
        if ($Target) { $verifyArgs += $Target }
        if ($Extra) { $verifyArgs += $Extra }
        $asJson = $false
        $useAffected = $false
        $unknownArgs = @()
        foreach ($arg in $verifyArgs) {
            switch ($arg) {
                '--json' { $asJson = $true }
                '--affected' { $useAffected = $true }
                default { $unknownArgs += $arg }
            }
        }
        $emitJsonFailure = {
            param([string]$Id, [int]$Code, [string]$Message)
            $report = [ordered]@{
                schema = 1
                mode = if ($useAffected) { 'affected' } else { 'full' }
                reason = $Message
                changed_files = @()
                checks = @([ordered]@{
                    id = $Id
                    status = 'fail'
                    exit_code = $Code
                    elapsed_ms = 0
                    detail = $Message
                })
                summary = [ordered]@{ ok = 0; failed = 1; skipped = 0 }
            }
            Write-Output ($report | ConvertTo-Json -Depth 8)
        }
        if ($unknownArgs.Count -gt 0) {
            $argumentMessage = 'Unexpected arguments: ' + ($unknownArgs -join ' ')
            if ($asJson) {
                & $emitJsonFailure 'arguments' 2 $argumentMessage
                exit 2
            }
            throw $argumentMessage
        }
        try {
            $verifyPy = Get-Python
        } catch {
            if ($asJson) {
                & $emitJsonFailure 'python' 1 $_.Exception.Message
                exit 1
            }
            throw
        }
        if ($asJson) {
            & $verifyPy -B -X utf8 "$root/tools/skills-check.py" --strict *> $null
            $precheckCode = $LASTEXITCODE
            if ($precheckCode -eq 0) {
                & $verifyPy -B -X utf8 "$root/tools/approval-scan.py" --untrusted "$root/skills" *> $null
                $precheckCode = $LASTEXITCODE
            }
            if ($precheckCode -ne 0) {
                & $emitJsonFailure 'precheck' $precheckCode "precheck failed with exit code $precheckCode"
                exit $precheckCode
            }
        } else {
            & $verifyPy -B -X utf8 "$root/tools/skills-check.py" --strict
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            & $verifyPy -B -X utf8 "$root/tools/approval-scan.py" --untrusted "$root/skills"
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }
        try {
            if ($asJson) {
                & pwsh -NoProfile -File "$root\scripts\skills-link.ps1" *> $null
                if ($LASTEXITCODE -ne 0) { throw "skills-link.ps1 завершился с кодом $LASTEXITCODE" }
                & $verifyPy "$root\scripts\index.py" $root "$root\index.html" projects *> $null
                if ($LASTEXITCODE -ne 0) { throw "index.py завершился с кодом $LASTEXITCODE" }
            } else {
                Update-Links
                Update-Index
            }
        } catch {
            if ($asJson) {
                & $emitJsonFailure 'prepare' 1 $_.Exception.Message
                exit 1
            }
            throw
        }
        $verifyParams = @('-NoProfile', '-File', "$root\hooks\verify.ps1")
        if ($asJson) { $verifyParams += '-Json' }
        if ($useAffected) { $verifyParams += '-Affected' }
        & pwsh @verifyParams
        exit $LASTEXITCODE
    }
    'check' {
        $options = @()
        if ($Target) { $options += $Target }
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/tier_runner.py" @options
        exit $LASTEXITCODE
    }
    'frontier-brief' {
        $options = @()
        if ($Target) { $options += $Target }
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/frontier_brief.py" @options
        exit $LASTEXITCODE
    }
    'index' { Update-Index; 'index.html обновлён' }
    'test' {
        if (!(Get-ChildItem -LiteralPath "$root\tests" -Filter 'test_*.py' -File)) { throw 'No tests found' }
        & (Get-Python) -B -m unittest discover -s "$root\tests" -v
        exit $LASTEXITCODE
    }
    'export' {
        $builder = Join-Path $root 'scripts/export-kit.py'
        if (!(Test-Path -LiteralPath $builder)) { throw 'Run export from the source checkout.' }
        if (!$Target) { throw 'hachi export <new-folder>' }
        & (Get-Python) $builder $Target
        exit $LASTEXITCODE
    }
    'report' {
        & (Get-Python) -B "$root/tools/eval-grade.py"
        exit $LASTEXITCODE
    }
    'pipeline' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B "$root/tools/pipeline.py" @options @Extra
        exit $LASTEXITCODE
    }
    'perpetual' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/perpetual.py" @options @Extra
        exit $LASTEXITCODE
    }
    { $_ -in 'round','dashboard','compare' } {
        $params = @($Command.ToLower())
        if ($Target) { $params += $Target }
        & (Get-Python) -B "$root/tools/rounds.py" @params
        exit $LASTEXITCODE
    }
    'mutate' {
        if ($Target -and $Target -ne 'strict') { throw 'hachi mutate [strict]' }
        $options = @()
        if ($Target) { $options += '--strict' }
        & (Get-Python) -B "$root\tests\mutation.py" @options
        exit $LASTEXITCODE
    }
    'evals' {
        & (Get-Python) "$root\tools\eval-catalog.py"
        exit $LASTEXITCODE
    }
    'junk' {
        $options = @()
        if ($Target) { $options += $Target }
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/junk.py" @options
        exit $LASTEXITCODE
    }
    'stats' {
        'каталог          файлов     размер'
        Get-ChildItem $root -Directory | Where-Object { !$_.LinkType -and $_.Name -notin 'projects','local','inbox','state','references','archive','scratch' } | Sort-Object Name | ForEach-Object {
            $s = Get-ChildItem $_.FullName -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum
            '{0,-16} {1,6} {2,10:N1} MB' -f $_.Name, $s.Count, ($s.Sum / 1MB)
        }
        $skills = @(Get-ChildItem "$root\skills" -Directory).Count
        $agents = @(Get-ChildItem "$root\agents" -File).Count
        $pages = @(Get-ChildItem "$root\wiki" -Filter *.md).Count
        "версия $((Get-Content "$root\VERSION" -TotalCount 1).Trim()) · скиллов $skills · агентов $agents · wiki $pages"
        $tracked = @(git -C $root ls-files 2>$null).Count
        $untracked = @(git -C $root status --porcelain --untracked-files=normal 2>$null | Where-Object { $_ -match '^\?\?' }).Count
        "git: tracked $tracked · untracked $untracked"
    }
    'skills' {
        if ($Target -eq 'check') {
            & (Get-Python) -B -X utf8 "$root\tools\skills-check.py" --strict
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            & (Get-Python) -B -X utf8 "$root\tools\approval-scan.py" --untrusted "$root\skills"
            exit $LASTEXITCODE
        }
        if ($Target) {
            & (Get-Python) "$root\tools\skills-check.py" --describe $Target
            exit $LASTEXITCODE
        }
        Get-ChildItem "$root\skills" -Directory | Sort-Object Name | ForEach-Object { $_.Name }
    }
    'skill' {
        $options = @()
        if ($Target) { $options += $Target }
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/skill_lock.py" @options
        exit $LASTEXITCODE
    }
    'task' {
        $options = @()
        if ($Target) { $options += $Target }
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/task_gate.py" @options
        exit $LASTEXITCODE
    }
    'init' {
        if (-not $Target) { throw 'использование: hachi init <папка-проекта>' }
        $dst = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Target)
        $result = & (Get-Python) -B -X utf8 "$root/tools/workspace.py" init $dst @Extra
        if ($LASTEXITCODE -eq 2) { $result; exit 2 }
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось создать проект. Проверьте путь и содержимое папки.' }
        "Проект создан: $dst"
        'Дальше: открой агента в папке проекта и прочитай AGENTS.md'
    }
    'models' {
        if ($Target -eq 'update') {
            & (Get-Python) -B -X utf8 "$root/tools/model_registry.py" update --root $root
            exit $LASTEXITCODE
        }
        '--- opencode: free / local / subq / muse'
        & opencode models 2>$null | Select-String -Pattern 'free|subq|basalt|muse|qwen4' | ForEach-Object { '  ' + $_.Line }
        '--- Basalt local (:8090)'
        try { (Invoke-RestMethod 'http://127.0.0.1:8090/v1/models' -TimeoutSec 2).data | ForEach-Object { '  basalt/' + $_.id } }
        catch { '  нет ответа (сервер не запущен)' }
        '--- Orca agents'
        & orca agent installed 2>$null | ForEach-Object { '  ' + $_ }
        '--- registry (models.dev / OpenRouter free / Basalt)'
        if (Test-Path "$root\state\models\registry.json") {
            $reg = Get-Content "$root\state\models\registry.json" -Raw -Encoding utf8 | ConvertFrom-Json
            "  fetched: $($reg.fetched_at); models.dev: $($reg.models_dev.models); OpenRouter free: $($reg.openrouter_free.Count); Basalt: $(($reg.basalt | ForEach-Object { $_.id }) -join ', ')"
            '  обновить: hachi models update'
        } else { '  нет снимка; запусти: hachi models update' }
        'Выбор - по уровню (rules\models\README.md), не по названию.'
    }
    'doctor' {
        function Check($name, $cond, $hint) { if ($cond) { "OK    $name" } else { "FAIL  $name - $hint"; $script:ok = $false } }
        $ok = $true
        Check 'python' (Get-Command python -ErrorAction SilentlyContinue) 'установи Python'
        Check 'pwsh' (Get-Command pwsh -ErrorAction SilentlyContinue) 'нужен PowerShell 7'
        Check 'git' ((Get-Command git -ErrorAction SilentlyContinue) -and (Test-Path "$root\.git")) 'нужен git-репозиторий'
        Check 'VERSION' (Test-Path "$root\VERSION") 'нет файла версии'
        & pwsh -NoProfile -File "$root/scripts/skills-link.ps1" -Check
        Check 'links' ($LASTEXITCODE -eq 0) 'scripts/skills-link.ps1'
        Check 'index.html' (Test-Path "$root\index.html") 'hachi index'
        Check 'EVAL_CATALOG.md' (Test-Path "$root\EVAL_CATALOG.md") 'hachi evals'
        $drive = (Get-Item -LiteralPath $root).PSDrive
        Check "место на $($drive.Root)" ($drive.Free -gt 1GB) 'нужен 1 GB на диске проекта'
        try { $n = @((Invoke-RestMethod 'http://127.0.0.1:8090/v1/models' -TimeoutSec 2).data).Count; "OK    Basalt (:8090, моделей $n)" }
        catch { 'WARN  Basalt (:8090) не отвечает - локальная модель недоступна, не критично' }
        if (Get-Command docker -ErrorAction SilentlyContinue) { "OK    docker ($((docker --version 2>$null | Select-Object -First 1)))" }
        else { 'WARN  docker не найден - sandbox-бэкенд недоступен, fail-closed' }
        $wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
        if ($wsl) {
            $distros = @(& wsl.exe -l -q 2>$null | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_ })
            if ($LASTEXITCODE -eq 0 -and $distros.Count -gt 0) { "OK    wsl (дистрибутивов $($distros.Count); явный бэкенд: sandbox.py --backend wsl --distro <name>)" }
            else { 'WARN  wsl.exe есть, но дистрибутивов WSL нет - WSL-бэкенд недоступен, fail-closed' }
        }
        else { 'WARN  wsl не найден - WSL-бэкенд недоступен, fail-closed' }
        if ($ok) { 'doctor: OK' } else { 'doctor: есть проблемы'; exit 1 }
    }
    'loop' {
        $flag = Get-LoopFlag
        switch ($Target) {
            'on' { New-Item -ItemType Directory -Force -Path (Split-Path $flag) | Out-Null; Set-Content -LiteralPath $flag -Value (Get-Date -Format o); 'loop: on (scheduler required)' }
            'off' {
                if (Test-Path -LiteralPath $flag -PathType Leaf) { Remove-Item -LiteralPath $flag -ErrorAction Stop }
                if (Test-Path -LiteralPath $flag) { throw 'Loop flag remains, check permissions' }
                'loop: off'
            }
            'check' { if (Test-Path -LiteralPath $flag -PathType Leaf) { exit 0 } else { exit 1 } }
            default { if ($Target) { throw 'hachi loop [on|off|check]' }; if (Test-Path -LiteralPath $flag -PathType Leaf) { 'loop: on' } else { 'loop: off' } }
        }
    }
    'agents' {
        if ($Target -eq 'console') {
            & (Get-Python) -B -X utf8 "$root\tools\perpetual.py" console @Extra
            exit $LASTEXITCODE
        }
        '--- Orca agents:'
        & orca agent list 2>$null | Select-Object -First 20 | ForEach-Object { '  ' + $_ }
        '--- последние раунды (state\traces):'
        $traces = @(Get-ChildItem "$root\state\traces" -Filter *.jsonl -ErrorAction SilentlyContinue | Sort-Object Name)
        if (-not $traces) { '  нет следов' }
        else {
            Get-Content $traces[-1].FullName -Tail 5 | ForEach-Object {
                try { $r = $_ | ConvertFrom-Json; '  {0} · {1} · {2} · {3}' -f $r.task, $r.model, $r.gate, $r.outcome } catch { throw 'Invalid trace. Run tools/trace-check.py' }
            }
        }
        'Полная картина агентов и воркеров: Orca UI (worktree -> agents) или orca worktree ps.'
    }
    'goal' { if (Test-Path "$root/state/goal.md") { Get-Content "$root/state/goal.md" } else { 'Set a local goal in state/goal.md' } }
    'resume' {
        '--- цель (state\goal.md, хвост):'
        if (Test-Path "$root/state/goal.md") { Get-Content "$root/state/goal.md" -Tail 12 } else { 'Set a local goal in state/goal.md' }
        '--- последние раунды (state\traces):'
        $traces = @(Get-ChildItem "$root\state\traces" -Filter *.jsonl -ErrorAction SilentlyContinue | Sort-Object Name)
        if ($traces) { Get-Content $traces[-1].FullName -Tail 3 } else { 'нет следов' }
        '--- рабочее дерево (первые 10):'
        git -C $root status --short 2>$null | Select-Object -First 10
        '--- дальше: hachi doctor; hachi verify; продолжить следующий шаг из цели'
    }
    'eval' {
        if (-not $Target) { throw 'использование: hachi eval <скилл> (dry-run; --run - напрямую tools\eval-run.py)' }
        & (Get-Python) "$root\tools\eval-run.py" $Target
        exit $LASTEXITCODE
    }
    'context' {
        if (!$Target) { throw 'использование: hachi context <export.json> [--json] [--write-transcript <file>]' }
        $options = @($Target)
        if ($Extra) { $options += $Extra }
        & (Get-Python) -B -X utf8 "$root/tools/context_inspect.py" @options
        exit $LASTEXITCODE
    }
    'harness-audit' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/harness-audit.py" @options @Extra
        exit $LASTEXITCODE
    }
    'arch-lint' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/arch_lint.py" @options @Extra
        exit $LASTEXITCODE
    }
    'harness-profile' {
        $options = @()
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/harness_profile.py" @options @Extra
        exit $LASTEXITCODE
    }
    'harness' {
        $chain = @()
        $id = $PID
        for ($i = 0; $i -lt 8 -and $id; $i++) {
            $p = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue
            if (-not $p) { break }
            $chain += [IO.Path]::GetFileNameWithoutExtension($p.Name).ToLower()
            $id = $p.ParentProcessId
        }
        'цепочка процессов: ' + ($chain -join ' <- ')
        $hints = @()
        if ($chain -match 'orca') { $hints += 'orca: worktree create --agent, agent launch --model/--effort, orchestration dispatch, automations create (wiki\multi-agent.md)' }
        if ($chain -match 'opencode') { $hints += 'opencode: субагенты через task; скиллы из .agents\skills и .claude\skills' }
        if ($chain -match 'dsh') { $hints += 'dsh: профили моделей rules\models\; следы через хуки' }
        if ($chain -match 'claude') { $hints += 'claude code: @AGENTS.md, .claude\skills' }
        if (-not $hints) { 'харнесс не распознан - работай по общему канону (rules\harness-system-prompt.md)' } else { $hints }
    }
    'version' { (Get-Content "$root\VERSION" -TotalCount 1).Trim() }
    'help' {
        @'
hachi - единый вход Hachinosu
  hachi pack [risks.json]  начать интервью или проверить состав без записи
  hachi update <dir> risks.json [apply TOKEN]  сравнить состав или применить просмотренный план
  hachi rollback <dir> ID  восстановить предыдущий состав из локальной копии
  hachi new my-store auto risks.json  создать проект по согласованным рискам
  hachi new my-store [core|full|minimal]  совместимые профили, по умолчанию core
  hachi plan "задача"  предложить карточки и проверки, без изменений
  hachi freshness  показать карточки с истёкшим сроком ревью
  hachi domain [name] [json] загрузить контракт или проверить наблюдения
  hachi feedback     обезличенные счётчики JSON в stdout
  hachi verify [--json] [--affected]  гейт: junction'ы, индекс, hooks\verify.ps1, тесты
  hachi check --tier 0|1|2 [--base SHA] [--json]  уровень проверок из tiers.toml
  hachi frontier-brief [--base SHA] [--json]  бриф для ревью фронтир-моделью (state\audits\frontier-review-brief.md)
  hachi index         пересобрать index.html
  hachi test          тесты (unittest)
  hachi mutate [strict] мутационный прогон по критичным скриптам
  hachi evals         пересобрать EVAL_CATALOG.md из eval-наборов скиллов
  hachi stats         инвентарь: размеры каталогов, счётчики, git tracked/untracked
  hachi junk scan|apply  мусор дисков: scan — отчёт (ничего не меняет); apply — только с --confirm
  hachi skills [check] список скиллов или проверка манифестов
  hachi skill lock|verify|approve|revoke|status [--json]  lock-файл скиллов и карантин
  hachi task validate|evidence|run <file|->  схемы task/evidence и pinned test gate
  hachi init <dir> [auto risks.json|core|full|minimal]  создать в новой или пустой папке
  hachi harness       определить текущий харнесс и подсказать его механизмы
  hachi harness-audit [paths] [--json] [--strict]  статический аудит инструкций харнесса
  hachi arch-lint [--json]  AST-проверка импортов и запретов Python-кода
  hachi harness-profile show <minimal|guided> [--json]  показать профиль harness (или list)
  hachi models [update] доступные модели (opencode, Basalt, Orca) и обновление registry
  hachi doctor        здоровье окружения и восстановление после сбоя
  hachi goal          текущая цель прогона (state\goal.md)
  hachi pipeline      управление раундами в Orca (develop | run 3 | stop | status | route "запрос")
  hachi orchestrate   рабочая копия, исполнитель, тесты, ревью и PR по номеру issue
  hachi perpetual     бесконечная задача качества: run [--rounds N] | daemon | stop | status | dashboard
  hachi resume        восстановить контекст после сна/сбоя: цель, следы, git status
  hachi loop [on|off] включить/выключить постоянный цикл (automation) и его статус
  hachi agents [console]  агенты Orca/OpenCode; console — read-only TUI [--once]
  hachi eval <скилл>  план прогона eval-кейсов скилла (dry-run)
  hachi context <export> [--json] [--write-transcript out]  инспекция OpenCode export: сообщения, токены, cut/tail, секции, tool-выводы
  hachi version       версия
  hachi report        оценки сохранённых прогонов
  hachi round <file>  дождаться воркеров Orca и проверить результат
  hachi dashboard     локальный отчёт о раундах
  hachi compare <file> проверить кандидата на одинаковых наборах
'@
        if (Test-Path "$root/scripts/export-kit.py") { '  hachi export <new-folder>  собрать публичный пакет' }
    }
    default { Write-Error "Unknown command $Command. Run hachi help." -ErrorAction Continue; exit 2 }
}
