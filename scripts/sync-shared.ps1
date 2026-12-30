# Explicit mirror check. Normal verification stays inside this checkout.
param([string]$MirrorRoot, [switch]$Apply)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$files = @('tools/claims-check.py', 'scripts/index.py')
$files += @(Get-ChildItem -LiteralPath (Join-Path $root 'skills') -Directory |
    ForEach-Object { "skills/$($_.Name)/SKILL.md" })
if ($Apply -and !$MirrorRoot) { throw 'Specify -MirrorRoot for -Apply' }
if ($MirrorRoot) {
    $mirror = (Resolve-Path -LiteralPath $MirrorRoot).Path
    if ($mirror -eq $root -or (Get-Item -LiteralPath $mirror -Force).LinkType) { throw 'Invalid mirror root' }
}
function Get-TextDigest($path) {
    $text = [IO.File]::ReadAllText($path).Replace([Environment]::NewLine, [string][char]10)
    [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($text)))
}
$checked = 0
$drift = 0
foreach ($file in $files) {
    $src = Join-Path $root $file
    if (!(Test-Path -LiteralPath $src -PathType Leaf)) { throw "Missing source $file" }
    if (!$MirrorRoot) { continue }
    $dst = $mirror
    foreach ($part in $file.Split('/')) {
        $dst = Join-Path $dst $part
        if ((Test-Path -LiteralPath $dst) -and (Get-Item -LiteralPath $dst -Force).LinkType) {
            throw "Indirect mirror path $file"
        }
    }
    if (!(Test-Path -LiteralPath $dst -PathType Leaf)) { continue }
    $checked++
    if ((Get-TextDigest $src) -eq (Get-TextDigest $dst)) { continue }
    if ($Apply) { Copy-Item -LiteralPath $src -Destination $dst -Force }
    if ((Get-TextDigest $src) -ne (Get-TextDigest $dst)) { "DIFF $file"; $drift++ }
}
if (!$MirrorRoot) { "Local sources $($files.Count). External mirrors not requested." }
elseif (!$checked) { throw 'No matching files under -MirrorRoot' }
else { "Compared $checked, differences $drift" }
if ($drift) { exit 1 }
