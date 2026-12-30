# Run from any directory. The CLI prepares generated files before running hooks.
& pwsh -NoProfile -File "$PSScriptRoot/tools/hachi.ps1" verify
exit $LASTEXITCODE
