$ErrorActionPreference = "Stop"

$workspace = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $workspace "logs"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

$logPath = Join-Path $logDir "faqs_cia_full_fetch.task.log"

& (Join-Path $PSScriptRoot "scrape_faqs_cia.ps1") `
    -UseCachedMetadata `
    -FetchDocuments `
    -DelayMs 0 `
    -LogEvery 100 *>> $logPath
