# -Check только проверяет обе проекции. Конфликты всегда останавливают гейт.
# Перед созданием ссылок (кроме -Check) проверяет skills, если инструменты доступны.
param([switch]$Check)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
if (-not $Check) {
    $checker = Join-Path $root 'tools\skills-check.py'
    $scanner = Join-Path $root 'tools\approval-scan.py'
    if (Test-Path -LiteralPath $checker -PathType Leaf) {
        $py = (Get-Command python -ErrorAction SilentlyContinue).Source
        if (-not $py -or $py -like '*WindowsApps*') { $py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
        if (-not $py) { throw 'python не найден: проверка skills перед линковкой невозможна' }
        & $py -B -X utf8 $checker --strict
        if ($LASTEXITCODE -ne 0) { throw 'skills-check не пройден: линковка отменена' }
        if (Test-Path -LiteralPath $scanner -PathType Leaf) {
            & $py -B -X utf8 $scanner --untrusted (Join-Path $root 'skills')
            if ($LASTEXITCODE -ne 0) { throw 'approval-scan не пройден: линковка отменена' }
        }
    }
}
$skills = @(Get-ChildItem -LiteralPath (Join-Path $root 'skills') -Directory)
if (-not $skills) { throw 'Нет каталогов скиллов.' }
$kind = if ($IsWindows) { 'Junction' } else { 'SymbolicLink' }
$comparison = if ($IsWindows) { 'OrdinalIgnoreCase' } else { 'Ordinal' }
foreach ($adapter in @('.claude', '.agents')) {
  $base = Join-Path $root $adapter
  $dir = Join-Path $base 'skills'
  foreach ($folder in @($base, $dir)) {
    if ((Get-Item -LiteralPath $folder -Force -ErrorAction SilentlyContinue).LinkType) {
      throw "Каталог адаптера не должен быть ссылкой: $folder"
    }
  }
  if (-not $Check -and -not (Test-Path -LiteralPath $dir)) {
    New-Item -ItemType Directory -Path $dir | Out-Null
  }
  foreach ($s in $skills) {
    if ($s.LinkType -or -not (Test-Path -LiteralPath (Join-Path $s.FullName 'SKILL.md') -PathType Leaf)) {
      throw "Проверь каталог скилла: $($s.Name)"
    }
    $link = Join-Path $dir $s.Name
    $item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    if (-not $item -and -not $Check) {
      $item = New-Item -ItemType $kind -Path $link -Target $s.FullName
    }
    if ($item.LinkType -ne $kind -or -not [string]::Equals($item.LinkTarget, $s.FullName, $comparison)) {
      throw "Нужна ссылка $link на $($s.FullName). Проверь конфликт и повтори запуск."
    }
  }
  if (@(Get-ChildItem -LiteralPath $dir -Force).Count -ne $skills.Count) {
    throw "В каталоге $dir есть лишние элементы. Проверь их перед повторным запуском."
  }
}
"Проверены оба адаптера, скиллов: $($skills.Count)."
