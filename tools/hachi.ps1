# hachi.ps1 - единый вход Hachinosu: verify, index, skills, init, version, help.
# Запуск: pwsh -NoProfile -File tools\hachi.ps1 <команда> [аргумент]
param(
    [Parameter(Position = 0)][string]$Command = 'help',
    [Parameter(Position = 1)][string]$Target,
    [Parameter(Position = 2,ValueFromRemainingArguments)][string[]]$Extra
)
$ErrorActionPreference = 'Stop'
if ($Extra -and $Command -notin 'pipeline','domain') { throw 'Unexpected arguments' }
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
    { $_ -in 'new','plan','freshness' } {
        $options = @($Command.ToLower())
        if ($Target) { $options += $Target }
        & (Get-Python) -B -X utf8 "$root/tools/workspace.py" @options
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
        Update-Links
        Update-Index
        & pwsh -NoProfile -File "$root\hooks\verify.ps1"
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
            & (Get-Python) "$root\tools\skills-check.py"
            exit $LASTEXITCODE
        }
        if ($Target) {
            & (Get-Python) "$root\tools\skills-check.py" --describe $Target
            exit $LASTEXITCODE
        }
        Get-ChildItem "$root\skills" -Directory | Sort-Object Name | ForEach-Object { $_.Name }
    }
    'init' {
        if (-not $Target) { throw 'использование: hachi init <папка-проекта>' }
        $src = Join-Path $root 'templates\starter'
        if (-not (Test-Path -LiteralPath $src)) { throw "шаблон не найден: $src" }
        $dst = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Target)
        if ((Test-Path -LiteralPath $dst) -and (Get-Item -LiteralPath $dst -Force).LinkType) { throw 'Destination is a link' }
        if ((Test-Path -LiteralPath $dst) -and (Get-ChildItem -LiteralPath $dst -Force)) { throw "папка не пуста: $dst" }
        New-Item -ItemType Directory -Force -Path $dst | Out-Null
        Get-ChildItem -LiteralPath $src -Force | ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $dst -Recurse -Force }
        "Проект создан: $dst"
        'Дальше: открой агента в папке проекта и прочитай AGENTS.md'
    }
    'models' {
        '--- opencode: free / local / subq / muse'
        & opencode models 2>$null | Select-String -Pattern 'free|subq|basalt|muse|qwen4' | ForEach-Object { '  ' + $_.Line }
        '--- Basalt local (:8090)'
        try { (Invoke-RestMethod 'http://127.0.0.1:8090/v1/models' -TimeoutSec 2).data | ForEach-Object { '  basalt/' + $_.id } }
        catch { '  нет ответа (сервер не запущен)' }
        '--- Orca agents'
        & orca agent installed 2>$null | ForEach-Object { '  ' + $_ }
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
  hachi new my-store  создать новый проект в projects или HACHI_PROJECTS и вывести путь
  hachi plan "задача"  предложить карточки и проверки, без изменений
  hachi freshness  показать карточки с истёкшим сроком ревью
  hachi domain [name] [json] загрузить контракт или проверить наблюдения
  hachi feedback     обезличенные счётчики JSON в stdout
  hachi verify        гейт: junction'ы, индекс, hooks\verify.ps1
  hachi index         пересобрать index.html
  hachi test          тесты (unittest)
  hachi mutate [strict] мутационный прогон по критичным скриптам
  hachi evals         пересобрать EVAL_CATALOG.md из eval-наборов скиллов
  hachi stats         инвентарь: размеры каталогов, счётчики, git tracked/untracked
  hachi skills [check] список скиллов или проверка манифестов
  hachi init <dir>    новый проект из шаблона templates\starter
  hachi harness       определить текущий харнесс и подсказать его механизмы
  hachi models        доступные модели (opencode, Basalt, Orca)
  hachi doctor        здоровье окружения и восстановление после сбоя
  hachi goal          текущая цель прогона (state\goal.md)
  hachi pipeline      управление раундами в Orca (develop | run 3 | stop | status | route "запрос")
  hachi resume        восстановить контекст после сна/сбоя: цель, следы, git status
  hachi loop [on|off] включить/выключить постоянный цикл (automation) и его статус
  hachi agents        агенты Orca и последние раунды из следов
  hachi eval <скилл>  план прогона eval-кейсов скилла (dry-run)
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
