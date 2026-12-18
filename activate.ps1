# Dot-source once in a PowerShell session. No profile or machine modifications.
Set-Alias -Name hachi -Value (Join-Path $PSScriptRoot 'tools/hachi.ps1') -Scope Local
