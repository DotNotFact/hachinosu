# -Check только проверяет обе проекции. Конфликты всегда останавливают гейт.
param([switch]$Check)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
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
