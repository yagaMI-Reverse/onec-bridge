# Демонстрационный прогон против мока 1С: генерация выписки -> два прогона подряд.
# Второй прогон должен создать НОЛЬ документов -- это и есть проверка идемпотентности.
#
#   .\scripts\demo.ps1              # правила + LLM (если есть GEMINI_API_KEY)
#   .\scripts\demo.ps1 -NoLlm       # только правила

param(
    [switch]$NoLlm,
    [int]$Port = 8099,
    [string]$Today = "2026-07-28"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:PYTHONPATH = "$root\src;$root\mock"
$llmFlag = if ($NoLlm) { "--no-llm" } else { "" }

Write-Host "== поднимаю мок 1С OData на порту $Port ==" -ForegroundColor Cyan
$env:PORT = "$Port"
$mock = Start-Process -PassThru -WindowStyle Hidden python -ArgumentList "mock\mock_odata.py"
Start-Sleep -Seconds 2

try {
    $url = "http://127.0.0.1:$Port/onec_bridge/odata/standard.odata"

    Write-Host "== генерирую синтетическую выписку ==" -ForegroundColor Cyan
    python -m onec_bridge.cli generate

    Write-Host "== проверяю публикацию OData ==" -ForegroundColor Cyan
    python -m onec_bridge.cli check --url $url

    Write-Host "== прогон 1 ==" -ForegroundColor Cyan
    python -m onec_bridge.cli run data\synthetic\statement.txt --url $url `
        --out runs\pass-1 --today $Today --note "прогон 1 (мок 1С)" $llmFlag

    Write-Host "== прогон 2: та же выписка ==" -ForegroundColor Cyan
    python -m onec_bridge.cli run data\synthetic\statement.txt --url $url `
        --out runs\pass-2 --today $Today --note "прогон 2: повтор той же выписки" $llmFlag

    Write-Host "== объектов в базе после двух прогонов ==" -ForegroundColor Cyan
    (Invoke-RestMethod "http://127.0.0.1:$Port/__counts").PSObject.Properties |
        ForEach-Object { Write-Host ("  {0,-45} {1}" -f $_.Name, $_.Value) }
}
finally {
    Stop-Process -Id $mock.Id -Force -ErrorAction SilentlyContinue
    Write-Host "мок остановлен" -ForegroundColor DarkGray
}

