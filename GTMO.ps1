$ErrorActionPreference = "Stop"
$QuotaDir = Join-Path ([Environment]::GetFolderPath("Desktop")) "Quota"

if (-not [System.IO.Directory]::Exists($QuotaDir)) {
    Write-Host "Missing folder: $QuotaDir" -ForegroundColor Red
    exit 1
}

$SourceDirs = [System.Collections.Generic.List[string]]::new()

foreach ($d in [System.IO.Directory]::EnumerateDirectories($QuotaDir)) {
    $name = [System.IO.Path]::GetFileName($d)
    if ($name.StartsWith("takeout-", [System.StringComparison]::OrdinalIgnoreCase) -or
        $name.Equals("Takeout", [System.StringComparison]::OrdinalIgnoreCase)) {
        $SourceDirs.Add($d)
    }
}

if ($SourceDirs.Count -eq 0) {
    Write-Host "No takeout-* or Takeout folders found inside $QuotaDir." -ForegroundColor Yellow
    exit 0
}

$FilesToMove = [System.Collections.Generic.List[string]]::new()
foreach ($src in $SourceDirs) {
    foreach ($fp in [System.IO.Directory]::EnumerateFiles($src, "*", [System.IO.SearchOption]::AllDirectories)) {
        $FilesToMove.Add(([System.IO.Path]::GetFullPath($fp)))
    }
}

function Get-UniqueDestPath {
    param([string]$TargetFolder, [string]$FileName)
    $candidate = Join-Path $TargetFolder $FileName
    if (-not [System.IO.File]::Exists($candidate)) { return $candidate }

    $base = [System.IO.Path]::GetFileNameWithoutExtension($FileName)
    $ext = [System.IO.Path]::GetExtension($FileName)
    $idx = 1
    while ($true) {
        $alt = Join-Path $TargetFolder ("{0}_{1}{2}" -f $base, $idx, $ext)
        if (-not [System.IO.File]::Exists($alt)) { return $alt }
        $idx++
    }
}

function Remove-EmptyDirs {
    param([string]$RootPath)
    if (-not [System.IO.Directory]::Exists($RootPath)) { return 0 }

    $removed = 0
    $subDirs = @([System.IO.Directory]::EnumerateDirectories($RootPath, "*", [System.IO.SearchOption]::AllDirectories)) |
        Sort-Object { $_.Length } -Descending

    foreach ($dir in $subDirs) {
        if (-not [System.IO.Directory]::Exists($dir)) { continue }
        if (-not [System.IO.Directory]::EnumerateFileSystemEntries($dir).GetEnumerator().MoveNext()) {
            try {
                [System.IO.File]::SetAttributes($dir, [System.IO.FileAttributes]::Normal)
                [System.IO.Directory]::Delete($dir)
                $removed++
            } catch {}
        }
    }

    if (-not [System.IO.Directory]::EnumerateFileSystemEntries($RootPath).GetEnumerator().MoveNext()) {
        try {
            [System.IO.File]::SetAttributes($RootPath, [System.IO.FileAttributes]::Normal)
            [System.IO.Directory]::Delete($RootPath)
            $removed++
        } catch {}
    }

    return $removed
}

$Moved = 0
$Renamed = 0
$Errors = 0
$Total = $FilesToMove.Count

for ($i = 0; $i -lt $Total; $i++) {
    if (($i % 250) -eq 0 -or $i -eq ($Total - 1)) {
        $pct = [int](((($i + 1) / [Math]::Max($Total, 1)) * 100))
        Write-Progress -Activity "Flattening Quota Takeouts" -Status "Moving $($i + 1) of $Total..." -PercentComplete $pct
    }

    $srcFile = $FilesToMove[$i]
    if (-not [System.IO.File]::Exists($srcFile)) { continue }

    $fName = [System.IO.Path]::GetFileName($srcFile)
    $dstFile = Get-UniqueDestPath -TargetFolder $QuotaDir -FileName $fName
    if ([System.IO.Path]::GetFileName($dstFile) -ne $fName) { $Renamed++ }

    try {
        [System.IO.File]::Move($srcFile, $dstFile)
        $Moved++
    } catch {
        $Errors++
        Write-Host "ERR moving $fName : $($_.Exception.Message)" -ForegroundColor Red
    }
}

$PrunedDirs = 0
foreach ($src in $SourceDirs) {
    $PrunedDirs += Remove-EmptyDirs -RootPath $src
}

Write-Progress -Activity "Flattening Quota Takeouts" -Completed
Write-Host "`nDone. Moved: $Moved | Collisions renamed: $Renamed | Empty folders deleted: $PrunedDirs | Errors: $Errors" -ForegroundColor Cyan
