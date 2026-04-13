param(
    [string]$BaseUrl = "http://www.faqs.org/cia",
    [string]$OutputDir = "data/faqs_cia",
    [switch]$FetchDocuments,
    [int]$MaxDocuments = 0,
    [int]$DelayMs = 250,
    [switch]$UseCachedMetadata,
    [int]$LogEvery = 100
)

$ErrorActionPreference = "Stop"

function Decode-Html {
    param([string]$Value)

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return ""
    }

    return [System.Net.WebUtility]::HtmlDecode($Value).Trim()
}

function Convert-ToIsoDate {
    param([string]$Value)

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $null
    }

    $date = [datetime]::Parse($Value, [System.Globalization.CultureInfo]::InvariantCulture)
    return $date.ToString("yyyy-MM-dd")
}

function Get-Page {
    param([string]$Url)

    Start-Sleep -Milliseconds $DelayMs
    return (Invoke-WebRequest -Uri $Url -UseBasicParsing).Content
}

function New-Directory {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path | Out-Null
    }
}

function Write-TextFile {
    param(
        [string]$Path,
        [string[]]$Content
    )

    $tempPath = "$Path.tmp"
    Set-Content -LiteralPath $tempPath -Value $Content -Encoding utf8
    Move-Item -LiteralPath $tempPath -Destination $Path -Force
}

function Write-Log {
    param([string]$Message)

    $timestamp = (Get-Date).ToString("s")
    $line = "[$timestamp] $Message"
    Write-Output $line
}

function Get-ParagraphText {
    param([string]$Html)

    $paragraphMatches = [regex]::Matches(
        $Html,
        "<p>(.*?)</p>",
        [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    )

    $paragraphs = foreach ($match in $paragraphMatches) {
        $text = $match.Groups[1].Value
        $text = [regex]::Replace($text, "<[^>]+>", " ")
        $text = Decode-Html $text
        $text = [regex]::Replace($text, "\s+", " ").Trim()
        if ($text) { $text }
    }

    return @($paragraphs)
}

$rootOutput = Join-Path $PSScriptRoot "..\$OutputDir"
$rootOutput = [System.IO.Path]::GetFullPath($rootOutput)
$documentsDir = Join-Path $rootOutput "documents"

New-Directory -Path $rootOutput
New-Directory -Path $documentsDir

$metadataPath = Join-Path $rootOutput "documents_metadata.jsonl"
$metadataCsvPath = Join-Path $rootOutput "documents_metadata.csv"
$periodsPath = Join-Path $rootOutput "periods.json"
$failedDocsPath = Join-Path $rootOutput "failed_documents.jsonl"

if ($UseCachedMetadata -and (Test-Path -LiteralPath $metadataPath) -and (Test-Path -LiteralPath $periodsPath)) {
    Write-Log "Loading cached metadata from disk."
    $periods = Get-Content -LiteralPath $periodsPath -Raw | ConvertFrom-Json
    $metadata = New-Object System.Collections.Generic.List[object]
    Get-Content -LiteralPath $metadataPath | ForEach-Object {
        if (-not [string]::IsNullOrWhiteSpace($_)) {
            $metadata.Add(($_ | ConvertFrom-Json))
        }
    }
} else {
    Write-Log "Refreshing index metadata from source."
    $indexHtml = Get-Page -Url "$BaseUrl/index.html"

    $periodMatches = [regex]::Matches(
        $indexHtml,
        "<a href='index_(\d+)\.html'>(.*?)</a>",
        [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    )

    $periods = foreach ($match in $periodMatches) {
        [pscustomobject]@{
            period_id = [int]$match.Groups[1].Value
            label = Decode-Html $match.Groups[2].Value
            index_url = "$BaseUrl/index_$($match.Groups[1].Value).html"
        }
    }

    $periods = $periods | Sort-Object period_id

    $metadata = New-Object System.Collections.Generic.List[object]

    foreach ($period in $periods) {
        $periodHtml = Get-Page -Url $period.index_url
        $docMatches = [regex]::Matches(
            $periodHtml,
            "<div class='articlelistitem'><a href='([^']+)'>(.*?)</a></div>\s*<div class='articlelistitemd'>released date ([^<]+)</div>",
            [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
            [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
        )

        foreach ($docMatch in $docMatches) {
            $relativePath = Decode-Html $docMatch.Groups[1].Value
            $title = Decode-Html $docMatch.Groups[2].Value
            $releaseDateRaw = Decode-Html $docMatch.Groups[3].Value
            $pathParts = $relativePath -split "/"
            $docNo = if ($pathParts.Length -ge 3) { $pathParts[2] } else { $null }

            $metadata.Add([pscustomobject]@{
                doc_no = $docNo
                title = $title
                release_date = Convert-ToIsoDate $releaseDateRaw
                release_date_raw = $releaseDateRaw
                period_id = $period.period_id
                period_label = $period.label
                mirror_path = $relativePath
                mirror_url = "$BaseUrl/$relativePath"
                foia_url = if ($docNo) { "http://www.foia.cia.gov/browse_docs.asp?doc_no=$docNo" } else { $null }
            })
        }
    }

    $metadataJsonl = $metadata | ForEach-Object { $_ | ConvertTo-Json -Compress -Depth 6 }
    Write-TextFile -Path $metadataPath -Content $metadataJsonl

    $csvTempPath = "$metadataCsvPath.tmp"
    $metadata | Export-Csv -LiteralPath $csvTempPath -NoTypeInformation -Encoding utf8
    Move-Item -LiteralPath $csvTempPath -Destination $metadataCsvPath -Force

    $periodsJson = $periods | ConvertTo-Json -Depth 4
    Write-TextFile -Path $periodsPath -Content $periodsJson
}

$documentsFetched = 0
$documentsSkipped = 0
$documentsFailed = 0

if ($FetchDocuments) {
    $docsToFetch = $metadata
    if ($MaxDocuments -gt 0) {
        $docsToFetch = $metadata | Select-Object -First $MaxDocuments
    }

    $eligibleCount = ($docsToFetch | Where-Object { $_.doc_no }).Count
    Write-Log "Preparing to fetch document bodies for $eligibleCount metadata records."

    foreach ($doc in $docsToFetch) {
        if (-not $doc.doc_no) {
            continue
        }

        $documentPath = Join-Path $documentsDir "$($doc.doc_no).json"
        if (Test-Path -LiteralPath $documentPath) {
            $documentsSkipped += 1
            continue
        }

        try {
            $docHtml = Get-Page -Url $doc.mirror_url

            $createdMatch = [regex]::Match(
                $docHtml,
                "<h2>Created:\s*(.*?)</h2>",
                [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )

            $periodLinkMatch = [regex]::Match(
                $docHtml,
                "Documents released in period:\s*(.*?)</a>",
                [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )

            $contentSectionMatch = [regex]::Match(
                $docHtml,
                "<h3>OCR scan of the original document, errors are possible</h3>(.*?)<a href=""http://www\.foia\.cia\.gov/browse_docs\.asp\?doc_no=.*?"".*?>Original document\.</a>",
                [System.Text.RegularExpressions.RegexOptions]::Singleline -bor
                [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )

            $paragraphs = if ($contentSectionMatch.Success) {
                Get-ParagraphText -Html $contentSectionMatch.Groups[1].Value
            } else {
                @()
            }

            $documentRecord = [pscustomobject]@{
                doc_no = $doc.doc_no
                title = $doc.title
                release_date = $doc.release_date
                created_date = if ($createdMatch.Success) { Convert-ToIsoDate (Decode-Html $createdMatch.Groups[1].Value) } else { $null }
                period_id = $doc.period_id
                period_label = if ($periodLinkMatch.Success) { Decode-Html $periodLinkMatch.Groups[1].Value } else { $doc.period_label }
                mirror_url = $doc.mirror_url
                foia_url = $doc.foia_url
                ocr_warning = $true
                paragraph_count = $paragraphs.Count
                text = ($paragraphs -join "`n`n")
                paragraphs = $paragraphs
            }

            $documentJson = $documentRecord | ConvertTo-Json -Depth 6
            Write-TextFile -Path $documentPath -Content $documentJson
            $documentsFetched += 1
        } catch {
            $documentsFailed += 1
            $failureRecord = [pscustomobject]@{
                doc_no = $doc.doc_no
                mirror_url = $doc.mirror_url
                error = $_.Exception.Message
                failed_at = (Get-Date).ToString("s")
            }
            Add-Content -LiteralPath $failedDocsPath -Value ($failureRecord | ConvertTo-Json -Compress -Depth 4) -Encoding utf8
            Write-Log "Failed doc $($doc.doc_no): $($_.Exception.Message)"
        }

        $processedCount = $documentsFetched + $documentsSkipped + $documentsFailed
        if (($LogEvery -gt 0) -and (($documentsFetched -eq 1) -or ($processedCount % $LogEvery -eq 0))) {
            Write-Log "Processed $processedCount / $eligibleCount documents. New: $documentsFetched. Skipped existing: $documentsSkipped. Failed: $documentsFailed."
        }
    }
}

$savedDocumentCount = (Get-ChildItem -LiteralPath $documentsDir -Filter "*.json" -File | Measure-Object).Count

$summary = [pscustomobject]@{
    source = "$BaseUrl/index.html"
    scraped_at = (Get-Date).ToString("s")
    period_count = $periods.Count
    document_count = $metadata.Count
    documents_fetched = $documentsFetched
    documents_skipped = $documentsSkipped
    documents_failed = $documentsFailed
    documents_saved_total = $savedDocumentCount
    output_files = @(
        "periods.json",
        "documents_metadata.jsonl",
        "documents_metadata.csv",
        "failed_documents.jsonl"
    )
}

if ($FetchDocuments) {
    $summary.output_files += "documents/*.json"
}

$summaryJson = $summary | ConvertTo-Json -Depth 4
Write-TextFile -Path (Join-Path $rootOutput "manifest.json") -Content $summaryJson

Write-Output "Periods: $($periods.Count)"
Write-Output "Metadata rows: $($metadata.Count)"
Write-Output "Documents fetched: $documentsFetched"
Write-Output "Documents skipped: $documentsSkipped"
Write-Output "Documents failed: $documentsFailed"
Write-Output "Output: $rootOutput"
