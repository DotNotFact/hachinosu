# verify.ps1 - гейт домашнего репозитория: свежесть index, ссылки карт, счётчики/junction'ы, копии канона.
# Запуск: pwsh -File hooks\verify.ps1 [-Json] [-Affected] [-Base HEAD]
# FAIL, а не SKIP: нет python — гейт красный (канон: «скилл/гейт, которого не видно, — это FAIL»).
param(
  [switch]$Json,
  [switch]$Affected,
  [string]$Base = 'HEAD'
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
# Не наследовать окружение git-хука (GIT_DIR/GIT_WORK_TREE/...): тесты и инструменты
# создают собственные временные git-репозитории и не должны попадать в домашний.
foreach ($name in @('GIT_DIR','GIT_WORK_TREE','GIT_INDEX_FILE','GIT_PREFIX','GIT_COMMON_DIR','GIT_OBJECT_DIRECTORY')) {
  Remove-Item -Path "Env:$name" -ErrorAction SilentlyContinue
}
$root = Split-Path $PSScriptRoot -Parent
$fail = 0
$checks = [System.Collections.Generic.List[object]]::new()
$mode = 'full'
$reason = $null
$changedFiles = @()
$selectedTests = @()

function Fail($m) {
  if (-not $Json) { "FAIL: $m" }
  $script:fail++
}

function Add-Check {
  param([string]$Id, [string]$Status, [int]$ExitCode, [long]$ElapsedMs, [string]$Detail)
  $script:checks.Add([ordered]@{
    id = $Id
    status = $Status
    exit_code = $ExitCode
    elapsed_ms = $ElapsedMs
    detail = $Detail
  })
}

function Start-Check { [System.Diagnostics.Stopwatch]::StartNew() }

# Python: настоящий интерпретатор, а не заглушка Microsoft Store.
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py -or $py -like '*WindowsApps*') { $py = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
if (-not $py) {
  Fail 'python не найден в PATH — index нельзя пересоздать и claims-check не запустить'
  Add-Check 'python' 'fail' 127 0 'python не найден в PATH'
}

# Выбор тестов: полный прогон по умолчанию, -Affected спрашивает tools\affected.py.
if ($Affected) {
  if (-not $py) {
    $mode = 'full'
    $reason = 'python не найден в PATH'
  } else {
    $affectedScript = Join-Path $root 'tools\affected.py'
    if (-not (Test-Path -LiteralPath $affectedScript -PathType Leaf)) {
      $mode = 'full'
      $reason = 'tools\affected.py not found'
    } else {
      $affectedRaw = & $py -B -X utf8 $affectedScript --root $root --base $Base --json 2>$null
      $affectedCode = $LASTEXITCODE
      if ($affectedCode -ne 0) {
        $mode = 'full'
        $reason = "affected.py exited with code $affectedCode"
      } else {
        try {
          $affectedReport = (($affectedRaw | ForEach-Object { "$_" }) -join "`n") | ConvertFrom-Json
          $mode = [string]$affectedReport.mode
          $reason = if ($null -ne $affectedReport.reason) { [string]$affectedReport.reason } else { $null }
          $changedFiles = @($affectedReport.changed_files | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_ })
          $selectedTests = @($affectedReport.test_modules | Where-Object { $null -ne $_ } | ForEach-Object { [string]$_ })
        } catch {
          $mode = 'full'
          $reason = "affected.py returned invalid JSON: $($_.Exception.Message)"
        }
      }
    }
    if ($mode -notin @('full', 'affected')) {
      $mode = 'full'
      if (-not $reason) { $reason = 'affected selection unavailable' }
    }
    if ($mode -eq 'full' -and -not $reason) { $reason = 'affected selection unavailable' }
    if (-not $Json -and $mode -eq 'full') { "affected: full run ($reason)" }
  }
}

# 1) index.html: пересоздать во временный файл и сравнить содержимое (git-статус не используется).
# Генератор считает ссылки от корня пакета независимо от пути вывода.
$watch = Start-Check
$indexPath = Join-Path $root 'index.html'
if ($py) {
  $scratch = Join-Path $root 'scratch\verify'
  New-Item -ItemType Directory -Force -Path $scratch | Out-Null
  $tmpIndex = Join-Path $scratch ("index-{0}.html" -f [guid]::NewGuid().ToString('N').Substring(0, 8))
  & $py "$root\scripts\index.py" $root $tmpIndex projects *> $null
  $indexCode = $LASTEXITCODE
  if ($indexCode -ne 0) {
    Fail "генератор index.py завершился с кодом $indexCode"
    $indexStatus = 'fail'
    $indexDetail = "генератор index.py завершился с кодом $indexCode"
  } elseif (-not (Test-Path -LiteralPath $indexPath)) {
    Fail 'index.html отсутствует — пересобери (scripts\index.py)'
    $indexStatus = 'fail'
    $indexCode = 1
    $indexDetail = 'index.html отсутствует'
  } else {
    $h1 = (Get-FileHash -LiteralPath $tmpIndex -Algorithm SHA256).Hash
    $h2 = (Get-FileHash -LiteralPath $indexPath -Algorithm SHA256).Hash
    if ($h1 -ne $h2) {
      Fail 'index.html устарел — пересобери (scripts\index.py); в git он не хранится, закоммить источник'
      $indexStatus = 'fail'
      $indexCode = 1
      $indexDetail = 'index.html устарел'
    } else {
      $indexStatus = 'ok'
      $indexDetail = 'index.html актуален'
    }
  }
  Remove-Item -LiteralPath $tmpIndex -Force -ErrorAction SilentlyContinue  # approval-scan: allow remove-force - cleanup temp
} else {
  $indexStatus = 'skip'
  $indexCode = 0
  $indexDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'index' $indexStatus $indexCode $watch.ElapsedMilliseconds $indexDetail

# 2) Ссылки карт: claims-check по всем картам сразу.
$watch = Start-Check
$claimsFails = @()
$claimsCode = 0
if ($py) {
  foreach ($map in @('AGENTS.md', 'README.md', 'USAGE.md', 'skills\README.md')) {
    $mp = Join-Path $root $map
    if (-not (Test-Path -LiteralPath $mp)) {
      $msg = "карта отсутствует: $map"
      Fail $msg
      $claimsFails += $msg
      if ($claimsCode -eq 0) { $claimsCode = 1 }
      continue
    }
    & $py "$root\tools\claims-check.py" $mp --roots $root *> $null
    if ($LASTEXITCODE -ne 0) {
      $msg = "claims-check: битые ссылки в $map (подробности: python tools\claims-check.py $map --roots $root)"
      Fail $msg
      $claimsFails += $msg
      $claimsCode = $LASTEXITCODE
    }
  }
  if ($claimsFails.Count -gt 0) {
    $claimsStatus = 'fail'
    $claimsDetail = $claimsFails -join '; '
  } else {
    $claimsStatus = 'ok'
    $claimsDetail = 'карты проверены: 4'
  }
} else {
  $claimsStatus = 'skip'
  $claimsDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'claims-check' $claimsStatus $claimsCode $watch.ElapsedMilliseconds $claimsDetail

# 3) У обоих адаптеров должны совпадать имена, типы и цели ссылок.
$watch = Start-Check
if ($Json) {
  $linkOut = & pwsh -NoProfile -File "$root\scripts\skills-link.ps1" -Check 2>&1
  $linkCode = $LASTEXITCODE
} else {
  & pwsh -NoProfile -File "$root\scripts\skills-link.ps1" -Check
  $linkCode = $LASTEXITCODE
}
if ($linkCode -ne 0) {
  Fail 'ошибка проверки ссылок скиллов'
  $linkStatus = 'fail'
  $linkDetail = 'ошибка проверки ссылок скиллов'
} else {
  $linkStatus = 'ok'
  $linkDetail = 'ссылки скиллов в порядке'
}
$watch.Stop()
Add-Check 'skills-link' $linkStatus $linkCode $watch.ElapsedMilliseconds $linkDetail

# 4) Копии общих артефактов не должны расходиться с каноном (Hachinosu).
$watch = Start-Check
$sync = Join-Path $root 'scripts\sync-shared.ps1'
if (Test-Path -LiteralPath $sync -PathType Leaf) {
  & pwsh -NoProfile -File $sync *> $null
  $syncCode = $LASTEXITCODE
  if ($syncCode -ne 0) {
    Fail 'копии общих артефактов разошлись с каноном (scripts\sync-shared.ps1)'
    $syncStatus = 'fail'
    $syncDetail = 'копии общих артефактов разошлись с каноном'
  } else {
    $syncStatus = 'ok'
    $syncDetail = 'копии совпадают с каноном'
  }
} else {
  Fail 'нет обязательного scripts\sync-shared.ps1'
  $syncCode = 1
  $syncStatus = 'fail'
  $syncDetail = 'нет обязательного scripts\sync-shared.ps1'
}
$watch.Stop()
Add-Check 'sync-shared' $syncStatus $syncCode $watch.ElapsedMilliseconds $syncDetail

# 5) Тесты кода: tools\ и скрипты (stdlib unittest, без зависимостей).
$watch = Start-Check
$tests = Join-Path $root 'tests'
$testStatus = 'ok'
$testCode = 0
$testDetail = 'ok'
if (-not (Test-Path -LiteralPath $tests -PathType Container)) {
  Fail 'нет каталога tests'
  $testStatus = 'fail'
  $testCode = 1
  $testDetail = 'нет каталога tests'
} elseif ($py) {
  # Временные файлы тестов - внутри репозитория, а не в системном Temp (меньше запросов прав).
  $scratchTmp = Join-Path $root 'scratch\tmp'
  New-Item -ItemType Directory -Force -Path $scratchTmp | Out-Null
  $env:TMP = $scratchTmp; $env:TEMP = $scratchTmp
  $testsAffectedOnly = $Affected -and $mode -eq 'affected'
  if ($testsAffectedOnly -and $selectedTests.Count -eq 0) {
    $testStatus = 'skip'
    $testDetail = 'no affected tests'
    if (-not $Json) { 'affected: no tests selected' }
  } else {
    if ($testsAffectedOnly) {
      Push-Location -LiteralPath $root
      try {
        $result = & $py -B -m unittest @selectedTests -q 2>&1
        $testCode = $LASTEXITCODE
      } finally {
        Pop-Location
      }
    } else {
      $result = & $py -B -m unittest discover -s $tests -q 2>&1
      $testCode = $LASTEXITCODE
    }
    if ($testCode -ne 0) {
      $failedNames = @($result | Where-Object { "$_" -match '^(FAIL|ERROR): [a-zA-Z0-9_]+ ' } |
        ForEach-Object { ("$_" -split ' ')[0..1] -join ' ' })
      if (-not $Json) { $failedNames }
      Fail 'тесты tests\ упали (python -m unittest discover -s tests)'
      $testStatus = 'fail'
      if ($failedNames.Count -gt 0) {
        $testDetail = 'тесты tests\ упали: ' + ($failedNames -join ', ')
      } else {
        $testDetail = 'тесты tests\ упали'
      }
      if ($testsAffectedOnly) { $testDetail = "$testDetail; modules: $($selectedTests -join ', ')" }
    } elseif (-not ($result -match '^Ran [1-9]\d* tests? in ')) {
      Fail 'не выполнено ни одного теста'
      $testStatus = 'fail'
      $testCode = 1
      $testDetail = 'не выполнено ни одного теста'
    } else {
      if (-not $Json) { $result -match '^Ran ' }
      $ranLine = @($result -match '^Ran ') | Select-Object -First 1
      $testDetail = ("$ranLine").Trim()
      if ($testsAffectedOnly) { $testDetail = "$testDetail; modules: $($selectedTests -join ', ')" }
    }
  }
} else {
  $testStatus = 'skip'
  $testDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'tests' $testStatus $testCode $watch.ElapsedMilliseconds $testDetail

# 6) Манифесты и безопасность скиллов: ошибки и предупреждения валят гейт.
$watch = Start-Check
$skillsStatus = 'ok'
$skillsCode = 0
$skillsDetail = 'скиллы в порядке'
if ($py) {
  & $py "$root\tools\skills-check.py" --strict *> $null
  $skillsCode = $LASTEXITCODE
  if ($skillsCode -ne 0) {
    Fail 'skills-check: ошибка манифеста/содержимого скилла (python tools\skills-check.py --strict)'
    $skillsStatus = 'fail'
    $skillsDetail = 'ошибка манифеста/содержимого скилла'
  }
} else {
  $skillsStatus = 'skip'
  $skillsDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'skills-check' $skillsStatus $skillsCode $watch.ElapsedMilliseconds $skillsDetail

$watch = Start-Check
$manifestId = 're-pin'
$manifestStatus = 'ok'
$manifestCode = 0
$manifestDetail = 'манифесты синхронизированы'
if ($py) {
  $repin = Join-Path $root 'scripts\re-pin.py'
  $exporter = Join-Path $root 'scripts\export-kit.py'
  if (Test-Path -LiteralPath $exporter -PathType Leaf) {
    if (-not (Test-Path -LiteralPath $repin -PathType Leaf)) {
      Fail 'нет scripts\re-pin.py — проверка синхронности манифестов невозможна'
      $manifestStatus = 'fail'
      $manifestCode = 1
      $manifestDetail = 'нет scripts\re-pin.py'
    } else {
      & $py $repin --check *> $null
      $manifestCode = $LASTEXITCODE
      if ($manifestCode -ne 0) {
        Fail 'манифесты не синхронизированы (python scripts\re-pin.py --check)'
        $manifestStatus = 'fail'
        $manifestDetail = 'манифесты не синхронизированы'
      }
    }
  } else {
    $manifestId = 'manifest-check'
    $manifestCheck = Join-Path $root 'tools\manifest-check.py'
    if (-not (Test-Path -LiteralPath $manifestCheck -PathType Leaf)) {
      Fail 'нет tools\manifest-check.py — проверка поставки невозможна'
      $manifestStatus = 'fail'
      $manifestCode = 1
      $manifestDetail = 'нет tools\manifest-check.py'
    } else {
      & $py "$root\tools\manifest-check.py" --root $root *> $null
      $manifestCode = $LASTEXITCODE
      if ($manifestCode -ne 0) {
        Fail 'поставка не совпадает с templates\public\manifest.sha256 (python tools\manifest-check.py)'
        $manifestStatus = 'fail'
        $manifestDetail = 'поставка не совпадает с manifest.sha256'
      } else {
        $manifestDetail = 'поставка совпадает с manifest.sha256'
      }
    }
  }
} else {
  $manifestStatus = 'skip'
  $manifestDetail = 'python не найден'
}
$watch.Stop()
Add-Check $manifestId $manifestStatus $manifestCode $watch.ElapsedMilliseconds $manifestDetail

# 7) EVAL_CATALOG.md: пересоздать во временный файл и сравнить содержимое.
$watch = Start-Check
$catalog = Join-Path $root 'EVAL_CATALOG.md'
if ($py) {
  $tmpCatalog = Join-Path $scratch ("eval-catalog-{0}.md" -f [guid]::NewGuid().ToString('N').Substring(0, 8))
  & $py "$root\tools\eval-catalog.py" $tmpCatalog *> $null
  $catalogCode = $LASTEXITCODE
  if ($catalogCode -ne 0) {
    Fail "eval-catalog.py завершился с кодом $catalogCode"
    $catalogStatus = 'fail'
    $catalogDetail = "eval-catalog.py завершился с кодом $catalogCode"
  } elseif (-not (Test-Path -LiteralPath $catalog)) {
    Fail 'EVAL_CATALOG.md отсутствует - собери (python tools\eval-catalog.py)'
    $catalogStatus = 'fail'
    $catalogCode = 1
    $catalogDetail = 'EVAL_CATALOG.md отсутствует'
  } else {
    $h1 = (Get-FileHash -LiteralPath $tmpCatalog -Algorithm SHA256).Hash
    $h2 = (Get-FileHash -LiteralPath $catalog -Algorithm SHA256).Hash
    if ($h1 -ne $h2) {
      Fail 'EVAL_CATALOG.md устарел - пересобери (python tools\eval-catalog.py)'
      $catalogStatus = 'fail'
      $catalogCode = 1
      $catalogDetail = 'EVAL_CATALOG.md устарел'
    } else {
      $catalogStatus = 'ok'
      $catalogDetail = 'EVAL_CATALOG.md актуален'
    }
  }
  Remove-Item -LiteralPath $tmpCatalog -Force -ErrorAction SilentlyContinue  # approval-scan: allow remove-force - cleanup temp
} else {
  $catalogStatus = 'skip'
  $catalogCode = 0
  $catalogDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'eval-catalog' $catalogStatus $catalogCode $watch.ElapsedMilliseconds $catalogDetail

# 8) Следы выполнения: если есть state\traces\*.jsonl - валидировать схему.
$watch = Start-Check
if ($py) {
  & $py "$root\tools\trace-check.py" *> $null
  $traceCode = $LASTEXITCODE
  if ($traceCode -ne 0) {
    Fail 'trace-check: след в state\traces\ нарушает схему (python tools\trace-check.py)'
    $traceStatus = 'fail'
    $traceDetail = 'след нарушает схему'
  } else {
    $traceStatus = 'ok'
    $traceDetail = 'следы соответствуют схеме'
  }
} else {
  $traceStatus = 'skip'
  $traceCode = 0
  $traceDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'trace-check' $traceStatus $traceCode $watch.ElapsedMilliseconds $traceDetail

# 9) Опасные команды в коде: HIGH валит гейт (approval-scan, контракт rules\approvals.md).
$watch = Start-Check
if ($py) {
  & $py "$root\tools\approval-scan.py" "$root\tools" "$root\scripts" "$root\hooks" "$root\tests" "$root\install.ps1" "$root\templates\starter" *> $null
  $scanCode = $LASTEXITCODE
  if ($scanCode -ne 0) {
    Fail 'approval-scan: опасная команда HIGH (python tools\approval-scan.py tools scripts hooks tests)'
    $scanStatus = 'fail'
    $scanDetail = 'опасная команда HIGH'
  } else {
    $scanStatus = 'ok'
    $scanDetail = 'опасных команд HIGH нет'
  }
} else {
  $scanStatus = 'skip'
  $scanCode = 0
  $scanDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'approval-scan' $scanStatus $scanCode $watch.ElapsedMilliseconds $scanDetail

$watch = Start-Check
if ($py) {
  & $py "$root\tools\approval-scan.py" --untrusted "$root\skills" *> $null
  $untrustedCode = $LASTEXITCODE
  if ($untrustedCode -ne 0) {
    Fail 'approval-scan: недоверенный код в skills (python tools\approval-scan.py --untrusted skills)'
    $untrustedStatus = 'fail'
    $untrustedDetail = 'недоверенный код в skills'
  } else {
    $untrustedStatus = 'ok'
    $untrustedDetail = 'недоверенного кода в skills нет'
  }
} else {
  $untrustedStatus = 'skip'
  $untrustedCode = 0
  $untrustedDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'approval-scan-skills' $untrustedStatus $untrustedCode $watch.ElapsedMilliseconds $untrustedDetail

# 10) Стиль кода: пустой catch, маркеры незавершённого в новом коде, as unknown с baseline (tools\style-baseline.json).
$watch = Start-Check
if ($py) {
  $styleGate = Join-Path $root 'tools\style_gate.py'
  if (-not (Test-Path -LiteralPath $styleGate -PathType Leaf)) {
    Fail 'нет tools\style_gate.py — проверка стиля невозможна'
    $styleStatus = 'fail'
    $styleCode = 1
    $styleDetail = 'нет tools\style_gate.py'
  } else {
    $styleArgs = @('-B', '-X', 'utf8', $styleGate, '--root', "$root", '--baseline', "$root\tools\style-baseline.json")
    if (Test-Path -LiteralPath (Join-Path $root 'scripts\export-kit.py') -PathType Leaf) {
      $styleArgs += @('--base', 'HEAD')
    }
    & $py @styleArgs *> $null
    $styleCode = $LASTEXITCODE
    if ($styleCode -ne 0) {
      Fail 'style-gate: нарушение стиля или ошибка гейта (python tools\style_gate.py --base HEAD)'
      $styleStatus = 'fail'
      $styleDetail = 'нарушение стиля или ошибка гейта'
    } else {
      $styleStatus = 'ok'
      $styleDetail = 'стиль в порядке'
    }
  }
} else {
  $styleStatus = 'skip'
  $styleCode = 0
  $styleDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'style-gate' $styleStatus $styleCode $watch.ElapsedMilliseconds $styleDetail

# 11) Контракты доменов.
$watch = Start-Check
if ($py) {
  if ($Json) {
    $domainOut = & $py -B -X utf8 "$root/domains/check.py" 2>&1
    $domainCode = $LASTEXITCODE
  } else {
    & $py -B -X utf8 "$root/domains/check.py"
    $domainCode = $LASTEXITCODE
  }
  if ($domainCode -ne 0) {
    Fail 'domain contracts'
    $domainStatus = 'fail'
    $domainDetail = 'domain contracts'
  } else {
    $domainStatus = 'ok'
    $domainDetail = 'domain contracts ok'
  }
} else {
  $domainStatus = 'skip'
  $domainCode = 0
  $domainDetail = 'python не найден'
}
$watch.Stop()
Add-Check 'domains' $domainStatus $domainCode $watch.ElapsedMilliseconds $domainDetail

# 12) Корни дисков: новая папка вне allowlist/baseline = FAIL (Блок 1.2; DISK-RULES.md).
# Гейт домашний: в portable-поставке tools\discipline_gate.py нет — видимый skip.
$watch = Start-Check
$rootsStatus = 'ok'
$rootsCode = 0
$rootsDetail = 'корни в пределах allowlist/baseline'
$gatePy = Join-Path $root 'tools\discipline_gate.py'
if (-not $py) {
  $rootsStatus = 'skip'
  $rootsDetail = 'python не найден'
} elseif (-not (Test-Path -LiteralPath $gatePy -PathType Leaf)) {
  $rootsStatus = 'skip'
  $rootsDetail = 'discipline_gate.py не в поставке — домашний гейт неактивен'
} else {
  $rootsOut = @(& $py -B -X utf8 $gatePy roots --baseline (Join-Path $root 'state\roots-baseline.json') 2>&1 | ForEach-Object { "$_" })
  $rootsCode = $LASTEXITCODE
  if ($rootsOut.Count -gt 0) { $rootsDetail = $rootsOut -join '; ' }
  if ($rootsCode -ne 0) {
    Fail 'корень диска: новая папка вне allowlist/baseline — DISK-RULES запрещает новые папки в корнях; разбор: python tools\discipline_gate.py roots'
    $rootsStatus = 'fail'
  }
}
$watch.Stop()
Add-Check 'roots-gate' $rootsStatus $rootsCode $watch.ElapsedMilliseconds $rootsDetail

# 13) Журнал: нормативные staged-изменения без state/journal.md в том же коммите = FAIL.
$watch = Start-Check
$journalStatus = 'ok'
$journalCode = 0
$journalDetail = 'журнал-синхрон не нарушен'
if (-not $py) {
  $journalStatus = 'skip'
  $journalDetail = 'python не найден'
} elseif (-not (Test-Path -LiteralPath $gatePy -PathType Leaf)) {
  $journalStatus = 'skip'
  $journalDetail = 'discipline_gate.py не в поставке — домашний гейт неактивен'
} else {
  $journalOut = @(& $py -B -X utf8 $gatePy journal --root $root 2>&1 | ForEach-Object { "$_" })
  $journalCode = $LASTEXITCODE
  if ($journalOut.Count -gt 0) { $journalDetail = $journalOut -join '; ' }
  if ($journalCode -ne 0) {
    Fail 'нормативные изменения (rules/, wiki/, domains/, skills/, AGENTS/CLAUDE/GUIDE/USAGE) без записи в журнал — добавь строку в state/journal.md в этот же коммит'
    $journalStatus = 'fail'
  }
}
$watch.Stop()
Add-Check 'journal-sync' $journalStatus $journalCode $watch.ElapsedMilliseconds $journalDetail

# 14) Карточки задач: done-строка local-plan без доказательства = FAIL.
$watch = Start-Check
$tasksStatus = 'ok'
$tasksCode = 0
$tasksDetail = 'done-строки с доказательствами'
if (-not $py) {
  $tasksStatus = 'skip'
  $tasksDetail = 'python не найден'
} elseif (-not (Test-Path -LiteralPath $gatePy -PathType Leaf)) {
  $tasksStatus = 'skip'
  $tasksDetail = 'discipline_gate.py не в поставке — домашний гейт неактивен'
} else {
  $tasksOut = @(& $py -B -X utf8 $gatePy tasks --root $root 2>&1 | ForEach-Object { "$_" })
  $tasksCode = $LASTEXITCODE
  if ($tasksOut.Count -gt 0) { $tasksDetail = $tasksOut -join '; ' }
  if ($tasksCode -ne 0) {
    Fail 'карточка done без доказательства (хэш/путь:строка/ссылка на журнал) — local-plan.md формат строки: ID | зависимости | done | команда+результат | файл/артефакт | остаток'
    $tasksStatus = 'fail'
  }
}
$watch.Stop()
Add-Check 'task-evidence' $tasksStatus $tasksCode $watch.ElapsedMilliseconds $tasksDetail

if ($Json) {
  $statuses = @($checks | ForEach-Object { $_.status })
  $report = [ordered]@{
    schema = 1
    mode = $mode
    reason = $reason
    changed_files = [object[]]@($changedFiles)
    checks = [object[]]$checks
    summary = [ordered]@{
      ok = @($statuses | Where-Object { $_ -eq 'ok' }).Count
      failed = @($statuses | Where-Object { $_ -eq 'fail' }).Count
      skipped = @($statuses | Where-Object { $_ -eq 'skip' }).Count
    }
  }
  Write-Output ($report | ConvertTo-Json -Depth 8)
  if ($fail) { exit 1 }
  exit 0
}
if ($fail) { "verify: FAIL ($fail)"; exit 1 }
'verify: OK'
