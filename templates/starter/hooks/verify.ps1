# verify.ps1 шаблона: карта, секреты, тесты. FAIL, а не SKIP.
# Запуск: pwsh -NoProfile -File hooks\verify.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$fail = 0
function Fail($m) { "FAIL: $m"; $script:fail++ }

$map = Join-Path $root 'AGENTS.md'
if (-not (Test-Path -LiteralPath $map)) { Fail 'AGENTS.md отсутствует' }
else {
    $lines = @(Get-Content -LiteralPath $map).Count
    if ($lines -eq 0 -or $lines -gt 100) { Fail "AGENTS.md содержит $lines строк, требуется от 1 до 100" }
}

# В Git проверяем индекс и новые файлы, без игнорируемого локального окружения.
if (Test-Path -LiteralPath (Join-Path $root '.git')) {
    $files = @(git -C $root ls-files --cached --others --exclude-standard)
    if ($LASTEXITCODE -ne 0) { Fail 'git ls-files не смог проверить состав проекта' }
} else {
    $files = @(Get-ChildItem -LiteralPath $root -Recurse -File -Force | ForEach-Object { $_.Name })
}
foreach ($file in $files) {
    if ([IO.Path]::GetFileName($file) -match '^(\.env(\..*)?|id_(rsa|ed25519|ecdsa)|.*\.(pem|key|pfx|p12))$') {
        Fail "проверь потенциально приватный файл и исключи его из Git: $file"
    }
}

$tests = Join-Path $root 'tests'
if (Test-Path -LiteralPath $tests -PathType Container) {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
    if (-not $py -or $py -like '*WindowsApps*') { $py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
    if (-not $py) { Fail 'python не найден - тесты не прогнать' }
    else {
        $result = & $py -B -m unittest discover -s $tests -q 2>&1
        if ($LASTEXITCODE -ne 0) { Fail 'тесты упали (python -m unittest discover -s tests)' }
        elseif (-not ($result -match '^Ran [1-9]\d* tests? in ')) { Fail 'не выполнено ни одного теста' }
    }
} else { Fail 'нет каталога tests' }

if ($fail) { "verify: FAIL ($fail)"; exit 1 }
'verify: OK'
