# По умолчанию только план. -Apply создаёт ссылки, существующие данные не заменяет.
# Запуск: pwsh -NoProfile -File install.ps1 -Harness all [-Apply]
param(
    [ValidateSet('all', 'claude', 'opencode')][string]$Harness = 'all',
    [switch]$Apply,
    [ValidateNotNullOrEmpty()][string]$HomeDirectory = $HOME
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$skills = @(Get-ChildItem -LiteralPath (Join-Path $root 'skills') -Directory | Sort-Object Name)
if (-not $skills) { throw 'Не найдены скиллы для установки.' }
$skillsCheck = Join-Path $root 'tools\skills-check.py'
$approvalScan = Join-Path $root 'tools\approval-scan.py'
foreach ($required in @($skillsCheck, $approvalScan)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "Не найден ${required}: установка отменена."
    }
}
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python -or $python -like '*WindowsApps*') {
    $python = (Get-Command python3 -ErrorAction SilentlyContinue).Source
}
if (-not $python) { throw 'python не найден: невозможно проверить skills перед установкой.' }
& $python -B -X utf8 $skillsCheck --strict
if ($LASTEXITCODE -ne 0) { throw 'skills-check не пройден: установка отменена.' }
& $python -B -X utf8 $approvalScan --untrusted (Join-Path $root 'skills')
if ($LASTEXITCODE -ne 0) { throw 'approval-scan не пройден: установка отменена.' }
$base = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($HomeDirectory)
$targets = @()
if ($Harness -in @('all', 'claude')) { $targets += Join-Path $base '.claude/skills' }
if ($Harness -in @('all', 'opencode')) { $targets += Join-Path $base '.agents/skills' }

$kind = if ($IsWindows) { 'Junction' } else { 'SymbolicLink' }
$comparison = if ($IsWindows) { 'OrdinalIgnoreCase' } else { 'Ordinal' }
$pending = @()
$conflicts = 0
$skipped = 0
foreach ($target in $targets) {
    "каталог: $target"
    foreach ($s in $skills) {
        if ($s.LinkType -or -not (Test-Path -LiteralPath (Join-Path $s.FullName 'SKILL.md') -PathType Leaf)) {
            throw "Проверь каталог скилла: $($s.Name)"
        }
        $link = Join-Path $target $s.Name
        $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
        if ($item) {
            if ($item.LinkType -in @('Junction','SymbolicLink') -and
                [string]::Equals($item.LinkTarget, $s.FullName, $comparison)) {
                $skipped++
            } else {
                "  конфликт: $link уже занят"
                $conflicts++
            }
            continue
        }
        "  + $($s.Name)"
        $pending += @{Path = $link; Target = $s.FullName}
    }
}
if ($conflicts) { throw "Конфликтов: $conflicts. Устрани их вручную или укажи другой -HomeDirectory. Изменений нет." }
if ($Apply) {
    foreach ($target in $targets) {
        if (-not (Test-Path -LiteralPath $target)) { New-Item -ItemType Directory -Path $target | Out-Null }
    }
    foreach ($entry in $pending) { New-Item -ItemType $kind @entry | Out-Null }
    "Ссылок создано: $($pending.Count), уже есть: $skipped"
} else { "Dry-run. Уже установлено: $skipped. Повтори с -Apply, чтобы установить." }
