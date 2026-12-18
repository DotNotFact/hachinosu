# verify.ps1 - гейт домашнего репозитория: свежесть index, ссылки карт, счётчики/junction'ы, копии канона.
# Запуск: pwsh -File hooks\verify.ps1
# FAIL, а не SKIP: нет python — гейт красный (канон: «скилл/гейт, которого не видно, — это FAIL»).

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$fail = 0
function Fail($m) { "FAIL: $m"; $script:fail++ }

# Python: настоящий интерпретатор, а не заглушка Microsoft Store.
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py -or $py -like '*WindowsApps*') { $py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
if (-not $py) { Fail 'python не найден в PATH — index нельзя пересоздать и claims-check не запустить' }

# 1) index.html: пересоздать во временный файл и сравнить содержимое (git-статус не используется).
# Генератор считает ссылки от корня пакета независимо от пути вывода.
$indexPath = Join-Path $root 'index.html'
if ($py) {
  $scratch = Join-Path $root 'scratch\verify'
  New-Item -ItemType Directory -Force -Path $scratch | Out-Null
  $tmpIndex = Join-Path $scratch ("index-{0}.html" -f [guid]::NewGuid().ToString('N').Substring(0, 8))
  & $py "$root\scripts\index.py" $root $tmpIndex projects *> $null
  if ($LASTEXITCODE -ne 0) { Fail "генератор index.py завершился с кодом $LASTEXITCODE" }
  elseif (-not (Test-Path -LiteralPath $indexPath)) { Fail 'index.html отсутствует — пересобери (scripts\index.py)' }
  else {
    $h1 = (Get-FileHash -LiteralPath $tmpIndex -Algorithm SHA256).Hash
    $h2 = (Get-FileHash -LiteralPath $indexPath -Algorithm SHA256).Hash
    if ($h1 -ne $h2) { Fail 'index.html устарел — пересобери (scripts\index.py); в git он не хранится, закоммить источник' }
  }
  Remove-Item -LiteralPath $tmpIndex -Force -ErrorAction SilentlyContinue
}

# 2) Ссылки карт: claims-check по всем картам сразу.
if ($py) {
  foreach ($map in @('AGENTS.md', 'README.md', 'USAGE.md', 'skills\README.md')) {
    $mp = Join-Path $root $map
    if (-not (Test-Path -LiteralPath $mp)) { Fail "карта отсутствует: $map"; continue }
    & $py "$root\tools\claims-check.py" $mp --roots $root *> $null
    if ($LASTEXITCODE -ne 0) { Fail "claims-check: битые ссылки в $map (подробности: python tools\claims-check.py $map --roots $root)" }
  }
}

# 3) У обоих адаптеров должны совпадать имена, типы и цели ссылок.
& pwsh -NoProfile -File "$root\scripts\skills-link.ps1" -Check
if ($LASTEXITCODE -ne 0) { Fail 'ошибка проверки ссылок скиллов' }

# 4) Копии общих артефактов не должны расходиться с каноном (Hachinosu).
$sync = Join-Path $root 'scripts\sync-shared.ps1'
if (Test-Path -LiteralPath $sync -PathType Leaf) {
  & pwsh -NoProfile -File $sync *> $null
  if ($LASTEXITCODE -ne 0) { Fail 'копии общих артефактов разошлись с каноном (scripts\sync-shared.ps1)' }
} else { Fail 'нет обязательного scripts\sync-shared.ps1' }

# 5) Тесты кода: tools\ и скрипты (stdlib unittest, без зависимостей).
$tests = Join-Path $root 'tests'
if (-not (Test-Path -LiteralPath $tests -PathType Container)) { Fail 'нет каталога tests' }
elseif ($py) {
  # Временные файлы тестов - внутри репозитория, а не в системном Temp (меньше запросов прав).
  $scratchTmp = Join-Path $root 'scratch\tmp'
  New-Item -ItemType Directory -Force -Path $scratchTmp | Out-Null
  $env:TMP = $scratchTmp; $env:TEMP = $scratchTmp
  $result = & $py -B -m unittest discover -s $tests -q 2>&1
  if ($LASTEXITCODE -ne 0) {
    $result | Where-Object { "$_" -match '^(FAIL|ERROR): [a-zA-Z0-9_]+ ' } |
      ForEach-Object { ("$_" -split ' ')[0..1] -join ' ' }
    Fail 'тесты tests\ упали (python -m unittest discover -s tests)'
  }
  elseif (-not ($result -match '^Ran [1-9]\d* tests? in ')) { Fail 'не выполнено ни одного теста' }
  else { $result -match '^Ran ' }
}

# 6) Манифесты скиллов: ошибки валят гейт, предупреждения - нет (миграция постепенная).
if ($py) {
  & $py "$root\tools\skills-check.py" *> $null
  if ($LASTEXITCODE -ne 0) { Fail 'skills-check: ошибка манифеста скилла (python tools\skills-check.py)' }
}

# 7) EVAL_CATALOG.md: пересоздать во временный файл и сравнить содержимое.
$catalog = Join-Path $root 'EVAL_CATALOG.md'
if ($py) {
  $tmpCatalog = Join-Path $scratch ("eval-catalog-{0}.md" -f [guid]::NewGuid().ToString('N').Substring(0, 8))
  & $py "$root\tools\eval-catalog.py" $tmpCatalog *> $null
  if ($LASTEXITCODE -ne 0) { Fail "eval-catalog.py завершился с кодом $LASTEXITCODE" }
  elseif (-not (Test-Path -LiteralPath $catalog)) { Fail 'EVAL_CATALOG.md отсутствует - собери (python tools\eval-catalog.py)' }
  else {
    $h1 = (Get-FileHash -LiteralPath $tmpCatalog -Algorithm SHA256).Hash
    $h2 = (Get-FileHash -LiteralPath $catalog -Algorithm SHA256).Hash
    if ($h1 -ne $h2) { Fail 'EVAL_CATALOG.md устарел - пересобери (python tools\eval-catalog.py)' }
  }
  Remove-Item -LiteralPath $tmpCatalog -Force -ErrorAction SilentlyContinue
}

# 8) Следы выполнения: если есть state\traces\*.jsonl - валидировать схему.
if ($py) {
  & $py "$root\tools\trace-check.py" *> $null
  if ($LASTEXITCODE -ne 0) { Fail 'trace-check: след в state\traces\ нарушает схему (python tools\trace-check.py)' }
}

# 9) Опасные команды в коде: HIGH валит гейт (approval-scan, контракт rules\approvals.md).
if ($py) {
  & $py "$root\tools\approval-scan.py" "$root\tools" "$root\scripts" "$root\hooks" "$root\tests" "$root\install.ps1" "$root\templates\starter" *> $null
  if ($LASTEXITCODE -ne 0) { Fail 'approval-scan: опасная команда HIGH (python tools\approval-scan.py tools scripts hooks tests)' }
}

if ($py) {
  & $py -B -X utf8 "$root/domains/check.py"
  if ($LASTEXITCODE -ne 0) { Fail 'domain contracts' }
}
if ($fail) { "verify: FAIL ($fail)"; exit 1 }
'verify: OK'
