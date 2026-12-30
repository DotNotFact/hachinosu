# Install a global `hachi` command shim into a directory that is already on PATH.
# Dry-run by default; -Apply writes only a missing or identical shim and refuses conflicts.
param(
    [string]$BinDirectory = (Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'),
    [switch]$Apply,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$root = Split-Path $PSScriptRoot -Parent
$target = Join-Path $root 'tools\hachi.ps1'
if (-not (Test-Path -LiteralPath $target -PathType Leaf)) { throw "Не найден $target" }
$bin = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BinDirectory).TrimEnd('\')
$shim = Join-Path $bin 'hachi.cmd'
$content = "@echo off`r`npwsh -NoProfile -File `"$target`" %*`r`nexit /b %errorlevel%`r`n"
$pathEntries = @(
    ($env:Path -split ';') +
    ([Environment]::GetEnvironmentVariable('Path', 'User') -split ';') +
    ([Environment]::GetEnvironmentVariable('Path', 'Machine') -split ';')
) | Where-Object { $_ } | ForEach-Object { $_.TrimEnd('\') }
if ($pathEntries -notcontains $bin) { throw "Каталог $bin не в PATH. Укажи каталог из PATH или добавь его явно." }
if (-not (Test-Path -LiteralPath $bin)) {
    if (-not $Apply) { "Каталог будет создан: $bin" }
    else { New-Item -ItemType Directory -Force -Path $bin | Out-Null }
}
$existing = $null
if (Test-Path -LiteralPath $shim -PathType Leaf) {
    $existing = Get-Content -LiteralPath $shim -Raw -Encoding utf8
}
if ($existing -eq $content) {
    "Уже установлено: $shim"
    exit 0
}
if ($existing -and -not $Force) {
    throw "Конфликт: $shim уже существует с другим содержимым. Изменений нет."
}
if (-not $Apply) {
    "Dry-run. Будет создан: $shim"
    $content.TrimEnd()
    exit 0
}
[System.IO.File]::WriteAllText($shim, $content, [System.Text.UTF8Encoding]::new($false))
"Установлено: $shim"
