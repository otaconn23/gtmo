param(
    [string]$QuotaDirOverride = "",
    [string]$ForcedMode = "",
    [string]$ForcedBurnVideos = ""
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.IO.Compression.FileSystem

$DefaultQuotaDir          = Join-Path ([Environment]::GetFolderPath("Desktop")) "Quota"
$ExifToolExe              = Join-Path $HOME "Downloads\exiftool\exiftool.exe"
$MaxThreads               = 6
$ZipConcurrency           = 3
$ReadChunkSize            = 250
$WriteChunkSize           = 2000
$VideoWriteChunkSize      = 100
$ExifTimeoutMs            = 45000
$ReadEmbeddedForNoJson    = $true
$SkipEmbeddedReadInDryRun = $true
$VerifyFilenameVsMetadata = $false
$SkipExifIfAlreadyMatches = $false
$DeleteProcessedZips      = $false
$DryRun                   = $false

$Utf8NoBom   = [System.Text.UTF8Encoding]::new($false)
$FnDateRegex = [regex]::new('(?<!\d)(20\d{2}|19\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])_([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$JsonTsRegex = [regex]::new('"(?:photoTakenTime|creationTime)"\s*:\s*\{[^{}]*?"timestamp"\s*:\s*"(\d+)"', [System.Text.RegularExpressions.RegexOptions]::Compiled)
$VideoExtSet = [System.Collections.Generic.HashSet[string]]::new([string[]]@(
    ".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".wmv", ".webm"
), [System.StringComparer]::OrdinalIgnoreCase)

if ([string]::IsNullOrWhiteSpace($QuotaDirOverride)) {
    $promptInput  = Read-Host "Enter path to Takeout/Quota folder [default: $DefaultQuotaDir]"
    $cleanedInput = if ($null -ne $promptInput) { $promptInput.Trim().Trim('"').Trim("'") } else { "" }
    $QuotaDir     = if ([string]::IsNullOrWhiteSpace($cleanedInput)) {
        $DefaultQuotaDir
    } else {
        [System.IO.Path]::GetFullPath($cleanedInput)
    }
} else {
    $QuotaDir = [System.IO.Path]::GetFullPath($QuotaDirOverride)
}

if (-not [System.IO.Directory]::Exists($QuotaDir)) {
    [System.IO.Directory]::CreateDirectory($QuotaDir) | Out-Null
}

if ([string]::IsNullOrWhiteSpace($ForcedMode)) {
    Write-Host "`nSelect run mode:" -ForegroundColor Cyan
    Write-Host "  [1] Dry run first, then ask to run full pass (default)"
    Write-Host "  [2] Full live run immediately"
    Write-Host "  [3] Dry run only"
    $modeChoice = Read-Host "Choice [1/2/3]"
    $modeChoice = if ($null -ne $modeChoice) { $modeChoice.Trim() } else { "" }
} else {
    $modeChoice = $ForcedMode.Trim()
}

$RunDryFirstThenLive = $false
$DryRunOnly          = $false
switch ($modeChoice) {
    "2" {
        $DryRun = $false
    }
    "3" {
        $DryRun = $true
        $DryRunOnly = $true
    }
    default {
        $DryRun = $true
        $RunDryFirstThenLive = $true
    }
}

if ([string]::IsNullOrWhiteSpace($ForcedBurnVideos)) {
    Write-Host "`nBurn metadata dates into video files too? (Slower; photos always get burned in live mode)" -ForegroundColor Cyan
    $vidChoice = Read-Host "Burn video metadata? [y/N]"
    $vidChoice = if ($null -ne $vidChoice) { $vidChoice.Trim().ToLowerInvariant() } else { "" }
    $BurnVideoMetadata = ($vidChoice -in @("y", "yes"))
} else {
    $BurnVideoMetadata = ($ForcedBurnVideos.Trim().ToLowerInvariant() -in @("y", "yes", "1", "true"))
}

$NeedsExifTool = (-not $DryRun) -or ($ReadEmbeddedForNoJson -and -not $SkipEmbeddedReadInDryRun)
if ($NeedsExifTool -and -not [System.IO.File]::Exists($ExifToolExe)) {
    Write-Host "Missing ExifTool: $ExifToolExe" -ForegroundColor Red
    exit 1
}

$SevenZipCandidates = @(
    (Join-Path $env:ProgramFiles "7-Zip\7z.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "7-Zip\7z.exe")
) | Where-Object { $_ -and [System.IO.File]::Exists($_) }
$SevenZipExe = if ($SevenZipCandidates) { $SevenZipCandidates[0] } else { $null }

$SharedPool = [runspacefactory]::CreateRunspacePool(1, $MaxThreads)
$SharedPool.Open()

class ExifToolSession {
    [string]$ExePath
    [System.Text.Encoding]$Encoding
    [int]$TimeoutMs
    [System.Diagnostics.Process]$Process
    [System.IO.StreamWriter]$Stdin
    [System.Text.StringBuilder]$StdoutSb
    [System.Threading.ManualResetEventSlim]$ReadyEvent
    [System.Threading.Tasks.Task]$StdoutTask
    [bool]$IsReady
    [bool]$LastTimedOut

    ExifToolSession([string]$exePath, [System.Text.Encoding]$encoding, [int]$timeoutMs) {
        $this.ExePath = $exePath
        $this.Encoding = $encoding
        $this.TimeoutMs = $timeoutMs
        $this.StartProcess()
    }

    [void] StartProcess() {
        $this.StdoutSb = [System.Text.StringBuilder]::new()
        $this.ReadyEvent = [System.Threading.ManualResetEventSlim]::new($false)
        $this.LastTimedOut = $false

        $psi = [System.Diagnostics.ProcessStartInfo]@{
            FileName               = $this.ExePath
            Arguments              = "-stay_open True -@ -"
            UseShellExecute        = $false
            RedirectStandardInput  = $true
            RedirectStandardOutput = $true
            RedirectStandardError  = $false
            CreateNoWindow         = $true
            StandardOutputEncoding = $this.Encoding
        }

        $this.Process = [System.Diagnostics.Process]::Start($psi)
        $this.Stdin = [System.IO.StreamWriter]::new($this.Process.StandardInput.BaseStream, $this.Encoding)
        $this.Stdin.AutoFlush = $false
        $this.Stdin.NewLine = "`n"
        $this.IsReady = $true

        $proc = $this.Process
        $outSb = $this.StdoutSb
        $readyEv = $this.ReadyEvent

        $this.StdoutTask = [System.Threading.Tasks.Task]::Run([Action]{
            while (-not $proc.StandardOutput.EndOfStream) {
                $line = $proc.StandardOutput.ReadLine()
                if ($null -eq $line) { break }
                if ($line.Trim() -eq "{ready}") {
                    $readyEv.Set()
                } else {
                    [void]$outSb.AppendLine($line)
                }
            }
            $readyEv.Set()
        })
    }

    [void] Restart() {
        $this.Dispose()
        $this.StartProcess()
    }

    [string] ExecuteArgs([string[]]$lines) {
        $this.LastTimedOut = $false
        if (-not $this.IsReady -or $null -eq $this.Process -or $this.Process.HasExited) {
            $this.StartProcess()
        }
        $this.StdoutSb.Clear() | Out-Null
        $this.ReadyEvent.Reset()

        foreach ($line in $lines) {
            $this.Stdin.WriteLine($line)
        }
        $this.Stdin.WriteLine("-echo3")
        $this.Stdin.WriteLine("{ready}")
        $this.Stdin.WriteLine("-execute")
        $this.Stdin.Flush()

        if (-not $this.ReadyEvent.Wait($this.TimeoutMs)) {
            $this.LastTimedOut = $true
            Write-Host "ExifTool batch timed out; restarting session..." -ForegroundColor DarkYellow
            $this.Restart()
            return ""
        }
        if ($this.Process.HasExited -and $this.StdoutSb.Length -eq 0) {
            $this.StartProcess()
            return ""
        }

        return $this.StdoutSb.ToString()
    }

    [void] Dispose() {
        try {
            if ($this.IsReady -and $null -ne $this.Process -and -not $this.Process.HasExited) {
                $this.Stdin.WriteLine("-stay_open")
                $this.Stdin.WriteLine("False")
                $this.Stdin.Flush()
                $this.Stdin.Close()
                if (-not $this.Process.WaitForExit(3000)) {
                    try { $this.Process.Kill() } catch {}
                }
            }
        } catch {}
        try { if ($null -ne $this.ReadyEvent) { $this.ReadyEvent.Set() } } catch {}
        try { if ($null -ne $this.StdoutTask) { $null = $this.StdoutTask.Wait(1000) } } catch {}
        try { if ($null -ne $this.ReadyEvent) { $this.ReadyEvent.Dispose() } } catch {}
        try { if ($null -ne $this.Process) { $this.Process.Dispose() } } catch {}
        $this.IsReady = $false
    }
}

$ExifSession = if ($NeedsExifTool) { [ExifToolSession]::new($ExifToolExe, $Utf8NoBom, $ExifTimeoutMs) } else { $null }

function Clear-ExifTemp {
    param([string]$RootDir)
    if (-not [System.IO.Directory]::Exists($RootDir)) { return }
    foreach ($f in [System.IO.Directory]::EnumerateFiles($RootDir, "*_exiftool_tmp*", [System.IO.SearchOption]::AllDirectories)) {
        try { [System.IO.File]::Delete($f) } catch {}
    }
}

function Run-Batches {
    param(
        [System.Collections.IList]$Items,
        [int]$BatchSize,
        [scriptblock]$Block,
        [object[]]$ExtraArgs,
        [System.Management.Automation.Runspaces.RunspacePool]$Pool
    )
    if ($Items.Count -eq 0) { return }
    $batchCount = [int][Math]::Ceiling($Items.Count / [double]$BatchSize)
    $batches = [System.Collections.Generic.List[object[]]]::new($batchCount)
    for ($i = 0; $i -lt $Items.Count; $i += $BatchSize) {
        $end = [Math]::Min($i + $BatchSize - 1, $Items.Count - 1)
        $len = $end - $i + 1
        $chunk = New-Object object[] $len
        for ($k = 0; $k -lt $len; $k++) { $chunk[$k] = $Items[$i + $k] }
        $batches.Add($chunk)
    }
    if ($batches.Count -eq 1) {
        & $Block $batches[0] @ExtraArgs
        return
    }
    $jobs = [System.Collections.Generic.List[object]]::new($batches.Count)
    foreach ($b in $batches) {
        $ps = [powershell]::Create().AddScript($Block)
        $null = $ps.AddArgument($b)
        foreach ($ea in $ExtraArgs) { [void]$ps.AddArgument($ea) }
        $ps.RunspacePool = $Pool
        $jobs.Add(@{ PS = $ps; H = $ps.BeginInvoke() })
    }
    foreach ($j in $jobs) {
        $null = $j.PS.EndInvoke($j.H)
        $j.PS.Dispose()
    }
}

function Write-DateGroupWithRetry {
    param(
        [string]$TimestampStr,
        [System.Collections.Generic.IList[string]]$FilePaths,
        [ExifToolSession]$Session
    )
    if ($null -eq $FilePaths -or $FilePaths.Count -eq 0) { return }

    $wl = [System.Collections.Generic.List[string]]@(
        "-charset", "filename=UTF8",
        "-overwrite_original", "-q", "-m",
        "-AllDates=$TimestampStr", "-DateTimeOriginal=$TimestampStr", "-CreateDate=$TimestampStr", "-ModifyDate=$TimestampStr",
        "-TrackCreateDate=$TimestampStr", "-TrackModifyDate=$TimestampStr", "-MediaCreateDate=$TimestampStr", "-MediaModifyDate=$TimestampStr",
        "-XMP:CreateDate=$TimestampStr", "-XMP:ModifyDate=$TimestampStr"
    )
    foreach ($fp in $FilePaths) { $wl.Add($fp) }
    $wl.Add("-execute")
    $null = $Session.ExecuteArgs($wl.ToArray())

    if ($Session.LastTimedOut) {
        if ($FilePaths.Count -eq 1) {
            Write-Host "SKIP slow file on metadata burn: $($FilePaths[0])" -ForegroundColor Yellow
            return
        }
        $mid = [int][Math]::Floor($FilePaths.Count / 2.0)
        $left = New-Object string[] $mid
        $right = New-Object string[] ($FilePaths.Count - $mid)
        [Array]::Copy($FilePaths.ToArray(), 0, $left, 0, $mid)
        [Array]::Copy($FilePaths.ToArray(), $mid, $right, 0, $FilePaths.Count - $mid)
        Write-DateGroupWithRetry -TimestampStr $TimestampStr -FilePaths $left -Session $Session
        Write-DateGroupWithRetry -TimestampStr $TimestampStr -FilePaths $right -Session $Session
    }
}

function Invoke-ExifWriteGroups {
    param(
        [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[hashtable]]]$DateBuckets,
        [ExifToolSession]$Session,
        [int]$PhotoChunkSize,
        [int]$VideoChunkSize,
        [bool]$IncludeVideos,
        [System.Collections.Generic.HashSet[string]]$VideoExts
    )
    if ($null -eq $Session -or $DateBuckets.Count -eq 0) { return }

    $photoBuckets = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[string]]]::new()
    $videoBuckets = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[string]]]::new()

    foreach ($kv in $DateBuckets.GetEnumerator()) {
        $ts = $kv.Key
        foreach ($it in $kv.Value) {
            $ext = [System.IO.Path]::GetExtension([string]$it.MediaPath)
            if ($VideoExts.Contains($ext)) {
                if (-not $IncludeVideos) { continue }
                $vb = $null
                if (-not $videoBuckets.TryGetValue($ts, [ref]$vb)) {
                    $vb = [System.Collections.Generic.List[string]]::new()
                    $videoBuckets[$ts] = $vb
                }
                $vb.Add([string]$it.MediaPath)
            } else {
                $pb = $null
                if (-not $photoBuckets.TryGetValue($ts, [ref]$pb)) {
                    $pb = [System.Collections.Generic.List[string]]::new()
                    $photoBuckets[$ts] = $pb
                }
                $pb.Add([string]$it.MediaPath)
            }
        }
    }

    if ($photoBuckets.Count -gt 0) {
        $pKeys = @($photoBuckets.Keys)
        for ($dIdx = 0; $dIdx -lt $pKeys.Count; $dIdx += $PhotoChunkSize) {
            $dEnd = [Math]::Min($dIdx + $PhotoChunkSize - 1, $pKeys.Count - 1)
            $wl = [System.Collections.Generic.List[string]]@("-charset", "filename=UTF8")
            $batchGroups = [System.Collections.Generic.List[hashtable]]::new()
            for ($m = $dIdx; $m -le $dEnd; $m++) {
                $t = $pKeys[$m]
                $files = $photoBuckets[$t]
                $batchGroups.Add(@{ Ts = $t; Files = $files })
                $wl.AddRange([string[]]@(
                    "-overwrite_original", "-q", "-m",
                    "-AllDates=$t", "-DateTimeOriginal=$t", "-CreateDate=$t", "-ModifyDate=$t",
                    "-TrackCreateDate=$t", "-TrackModifyDate=$t", "-MediaCreateDate=$t", "-MediaModifyDate=$t",
                    "-XMP:CreateDate=$t", "-XMP:ModifyDate=$t"
                ))
                foreach ($fp in $files) { $wl.Add($fp) }
                $wl.Add("-execute")
            }
            $null = $Session.ExecuteArgs($wl.ToArray())
            if ($Session.LastTimedOut) {
                foreach ($g in $batchGroups) {
                    Write-DateGroupWithRetry -TimestampStr $g.Ts -FilePaths $g.Files -Session $Session
                }
            }
        }
    }

    if ($IncludeVideos -and $videoBuckets.Count -gt 0) {
        $vKeys = @($videoBuckets.Keys)
        for ($dIdx = 0; $dIdx -lt $vKeys.Count; $dIdx += $VideoChunkSize) {
            $dEnd = [Math]::Min($dIdx + $VideoChunkSize - 1, $vKeys.Count - 1)
            $wl = [System.Collections.Generic.List[string]]@("-charset", "filename=UTF8")
            $batchGroups = [System.Collections.Generic.List[hashtable]]::new()
            for ($m = $dIdx; $m -le $dEnd; $m++) {
                $t = $vKeys[$m]
                $files = $videoBuckets[$t]
                $batchGroups.Add(@{ Ts = $t; Files = $files })
                $wl.AddRange([string[]]@(
                    "-overwrite_original", "-q", "-m",
                    "-AllDates=$t", "-DateTimeOriginal=$t", "-CreateDate=$t", "-ModifyDate=$t",
                    "-TrackCreateDate=$t", "-TrackModifyDate=$t", "-MediaCreateDate=$t", "-MediaModifyDate=$t",
                    "-XMP:CreateDate=$t", "-XMP:ModifyDate=$t"
                ))
                foreach ($fp in $files) { $wl.Add($fp) }
                $wl.Add("-execute")
            }
            $null = $Session.ExecuteArgs($wl.ToArray())
            if ($Session.LastTimedOut) {
                foreach ($g in $batchGroups) {
                    Write-DateGroupWithRetry -TimestampStr $g.Ts -FilePaths $g.Files -Session $Session
                }
            }
        }
    }
}

function Get-UniqueDestPath {
    param(
        [string]$TargetFolder,
        [string]$FileName,
        [System.Collections.Generic.Dictionary[string, int]]$IndexCache
    )
    $candidate = Join-Path $TargetFolder $FileName
    if (-not [System.IO.File]::Exists($candidate)) { return $candidate }

    $base = [System.IO.Path]::GetFileNameWithoutExtension($FileName)
    $ext  = [System.IO.Path]::GetExtension($FileName)
    $key  = ($base + "|" + $ext).ToLowerInvariant()
    $idx  = 1
    if ($IndexCache.TryGetValue($key, [ref]$idx) -and $idx -lt 1) { $idx = 1 }
    while ($true) {
        $alt = Join-Path $TargetFolder ("{0}_{1}{2}" -f $base, $idx, $ext)
        $idx++
        if (-not [System.IO.File]::Exists($alt)) {
            $IndexCache[$key] = $idx
            return $alt
        }
    }
}

function Remove-EmptyDirs {
    param([string]$RootPath, [bool]$IsDryRun)
    if (-not [System.IO.Directory]::Exists($RootPath)) { return 0 }
    $removed = 0
    $subDirs = @([System.IO.Directory]::EnumerateDirectories($RootPath, "*", [System.IO.SearchOption]::AllDirectories)) |
        Sort-Object { $_.Length } -Descending
    foreach ($dir in $subDirs) {
        if (-not [System.IO.Directory]::Exists($dir)) { continue }
        if (-not [System.IO.Directory]::EnumerateFileSystemEntries($dir).GetEnumerator().MoveNext()) {
            $removed++
            if (-not $IsDryRun) {
                try { [System.IO.File]::SetAttributes($dir, [System.IO.FileAttributes]::Normal); [System.IO.Directory]::Delete($dir) } catch { $removed-- }
            }
        }
    }
    if (-not [System.IO.Directory]::EnumerateFileSystemEntries($RootPath).GetEnumerator().MoveNext()) {
        $removed++
        if (-not $IsDryRun) {
            try { [System.IO.File]::SetAttributes($RootPath, [System.IO.FileAttributes]::Normal); [System.IO.Directory]::Delete($RootPath) } catch { $removed-- }
        }
    }
    return $removed
}

function Get-DateFromFilename {
    param([string]$FileName)
    $m = $FnDateRegex.Match($FileName)
    if (-not $m.Success) { return $null }
    $dtStr = "{0}:{1}:{2} {3}:{4}:{5}" -f $m.Groups[1].Value, $m.Groups[2].Value, $m.Groups[3].Value, $m.Groups[4].Value, $m.Groups[5].Value, $m.Groups[6].Value
    try { return [datetime]::ParseExact($dtStr, "yyyy:MM:dd HH:mm:ss", $null) } catch { return $null }
}

function Find-Json {
    param(
        [string]$Dir,
        [string]$Name,
        [string]$Base,
        [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[object[]]]]$Map
    )
    $list = $null
    if (-not $Map.TryGetValue($Dir, [ref]$list)) { return $null }

    $c1 = "$Name.supplemental-metadata.json"
    $c2 = "$Name.json"
    $c3 = "$Base.supplemental-metadata.json"
    $c4 = "$Base.json"

    for ($i = 0; $i -lt $list.Count; $i++) {
        $jn = [string]$list[$i][1]
        if ($jn.Equals($c1, [System.StringComparison]::OrdinalIgnoreCase) -or
            $jn.Equals($c2, [System.StringComparison]::OrdinalIgnoreCase) -or
            $jn.Equals($c3, [System.StringComparison]::OrdinalIgnoreCase) -or
            $jn.Equals($c4, [System.StringComparison]::OrdinalIgnoreCase)) {
            return [string]$list[$i][0]
        }
    }

    $nameLen = $Name.Length
    $baseLen = $Base.Length
    for ($i = 0; $i -lt $list.Count; $i++) {
        $jn = [string]$list[$i][1]
        if ($jn.Length -gt $nameLen -and $jn.StartsWith($Name, [System.StringComparison]::OrdinalIgnoreCase)) {
            $ch = $jn[$nameLen]
            if ($ch -eq '.' -or $ch -eq '(') { return [string]$list[$i][0] }
        }
        if ($jn.Length -gt $baseLen -and $jn.StartsWith($Base, [System.StringComparison]::OrdinalIgnoreCase)) {
            $ch = $jn[$baseLen]
            if ($ch -eq '.' -or $ch -eq '(') { return [string]$list[$i][0] }
        }
    }
    return $null
}

Clear-ExifTemp -RootDir $QuotaDir
$launchLiveAfterExit = $false

try {
    if ($DryRun) {
        Write-Host "`nDRY RUN ENABLED: No files, metadata, timestamps, or folders will be modified." -ForegroundColor Magenta
    } else {
        Write-Host "`nLIVE RUN ENABLED: Burning metadata dates, syncing OS timestamps, and cleaning up matched JSONs." -ForegroundColor Cyan
    }

    $ZipFiles = [System.Collections.Generic.List[string]]::new()
    foreach ($fp in [System.IO.Directory]::EnumerateFiles($QuotaDir, "*.zip", [System.IO.SearchOption]::TopDirectoryOnly)) {
        $ZipFiles.Add($fp)
    }

    $StagingRoots = [System.Collections.Generic.List[string]]::new()
    $ExtractedZips = [System.Collections.Generic.List[string]]::new()
    $ZipsExtracted = 0
    $ZipErrors = 0

    if ($ZipFiles.Count -gt 0 -and -not $DryRun) {
        Write-Progress -Activity "Quota Pipeline" -Status "Extracting $($ZipFiles.Count) zip archives..." -PercentComplete 6
        $zipQueue = [System.Collections.Concurrent.ConcurrentQueue[string]]::new($ZipFiles)
        $zipResults = [System.Collections.Concurrent.ConcurrentBag[hashtable]]::new()
        $zPool = [runspacefactory]::CreateRunspacePool(1, [Math]::Min($ZipConcurrency, $ZipFiles.Count))
        $zPool.Open()
        $zJobs = [System.Collections.Generic.List[object]]::new()
        try {
            for ($t = 0; $t -lt [Math]::Min($ZipConcurrency, $ZipFiles.Count); $t++) {
                $ps = [powershell]::Create().AddScript({
                    param($q, $res, $qDir, $szExe)
                    $zf = $null
                    while ($q.TryDequeue([ref]$zf)) {
                        $stageDir = Join-Path $qDir ("_stage_" + [System.IO.Path]::GetFileNameWithoutExtension($zf) + "_" + [Guid]::NewGuid().ToString("N").Substring(0, 6))
                        try {
                            [System.IO.Directory]::CreateDirectory($stageDir) | Out-Null
                            if ($szExe) {
                                $qZip = '"' + ($zf -replace '"', '\"') + '"'
                                $qOut = '"' + ($stageDir.TrimEnd('\') -replace '"', '\"') + '"'
                                $psi = [System.Diagnostics.ProcessStartInfo]@{
                                    FileName = $szExe; Arguments = "x $qZip -o$qOut -y -bso0 -bse1"
                                    UseShellExecute = $false; RedirectStandardOutput = $true; RedirectStandardError = $true; CreateNoWindow = $true
                                }
                                $p = [System.Diagnostics.Process]::Start($psi)
                                $err = $p.StandardError.ReadToEndAsync()
                                $null = $p.StandardOutput.ReadToEnd()
                                $p.WaitForExit()
                                $errTxt = $err.GetAwaiter().GetResult()
                                if ($p.ExitCode -ne 0) { throw "7z exit $($p.ExitCode): $errTxt" }
                            } else {
                                [System.IO.Compression.ZipFile]::ExtractToDirectory($zf, $stageDir)
                            }
                            $res.Add(@{ Ok = $true; StageDir = $stageDir; ZipPath = $zf })
                        } catch {
                            if ([System.IO.Directory]::Exists($stageDir)) { try { [System.IO.Directory]::Delete($stageDir, $true) } catch {} }
                            $res.Add(@{ Ok = $false; Name = [System.IO.Path]::GetFileName($zf); Err = $_.Exception.Message })
                        }
                    }
                }).AddArgument($zipQueue).AddArgument($zipResults).AddArgument($QuotaDir).AddArgument($SevenZipExe)
                $ps.RunspacePool = $zPool
                $zJobs.Add(@{ PS = $ps; H = $ps.BeginInvoke() })
            }
            foreach ($j in $zJobs) { $null = $j.PS.EndInvoke($j.H); $j.PS.Dispose() }
        } finally { $zPool.Close(); $zPool.Dispose() }

        foreach ($r in $zipResults) {
            if ($r.Ok) {
                $ZipsExtracted++
                $StagingRoots.Add($r.StageDir)
                $ExtractedZips.Add($r.ZipPath)
            } else {
                $ZipErrors++
                Write-Host "ERR zip $($r.Name): $($r.Err)" -ForegroundColor Red
            }
        }
    } elseif ($ZipFiles.Count -gt 0 -and $DryRun) {
        $ZipsExtracted = $ZipFiles.Count
    }

    $SourceTrees = [System.Collections.Generic.List[string]]::new()
    foreach ($sr in $StagingRoots) { $SourceTrees.Add($sr) }
    foreach ($d in [System.IO.Directory]::EnumerateDirectories($QuotaDir)) {
        if ($SourceTrees.Contains($d)) { continue }
        $name = [System.IO.Path]::GetFileName($d)
        if ($name.StartsWith("takeout-", [System.StringComparison]::OrdinalIgnoreCase) -or $name.Equals("Takeout", [System.StringComparison]::OrdinalIgnoreCase)) {
            $SourceTrees.Add($d)
        }
    }

    Write-Progress -Activity "Quota Pipeline" -Status "Indexing sizes, pairing sidecars & deduplicating..." -PercentComplete 18

    $SizeBuckets = [System.Collections.Generic.Dictionary[long, System.Collections.Generic.List[string]]]::new()
    $TopFiles = [System.Collections.Generic.List[string]]::new()
    $NestedMediaFiles = [System.Collections.Generic.List[string]]::new()
    $NestedJsonFiles = [System.Collections.Generic.List[string]]::new()
    $SourceDirJsons = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[object[]]]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $rootDirInfo = [System.IO.DirectoryInfo]::new($QuotaDir)

    foreach ($fsi in $rootDirInfo.EnumerateFileSystemInfos("*", [System.IO.SearchOption]::TopDirectoryOnly)) {
        if ($fsi -isnot [System.IO.FileInfo]) { continue }
        if ($fsi.Name.EndsWith(".zip", [System.StringComparison]::OrdinalIgnoreCase)) { continue }
        $b = $null
        if (-not $SizeBuckets.TryGetValue($fsi.Length, [ref]$b)) { $b = [System.Collections.Generic.List[string]]::new(); $SizeBuckets[$fsi.Length] = $b }
        $b.Add($fsi.FullName)
        $TopFiles.Add($fsi.FullName)
    }

    foreach ($tree in $SourceTrees) {
        if (-not [System.IO.Directory]::Exists($tree)) { continue }
        $treeInfo = [System.IO.DirectoryInfo]::new($tree)
        foreach ($fsi in $treeInfo.EnumerateFileSystemInfos("*", [System.IO.SearchOption]::AllDirectories)) {
            if ($fsi -isnot [System.IO.FileInfo]) { continue }
            $n = $fsi.Name
            if ($n -like "*_exiftool_tmp*") { continue }
            if ($n.EndsWith(".json", [System.StringComparison]::OrdinalIgnoreCase)) {
                $d = $fsi.DirectoryName
                $jb = $null
                if (-not $SourceDirJsons.TryGetValue($d, [ref]$jb)) { $jb = [System.Collections.Generic.List[object[]]]::new(); $SourceDirJsons[$d] = $jb }
                $jb.Add(@($fsi.FullName, $n))
                $NestedJsonFiles.Add($fsi.FullName)
                continue
            }
            $b = $null
            if (-not $SizeBuckets.TryGetValue($fsi.Length, [ref]$b)) { $b = [System.Collections.Generic.List[string]]::new(); $SizeBuckets[$fsi.Length] = $b }
            $b.Add($fsi.FullName)
            $NestedMediaFiles.Add($fsi.FullName)
        }
    }

    $PairedJsonByMedia = [System.Collections.Generic.Dictionary[string, string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($mf in $NestedMediaFiles) {
        $mName = [System.IO.Path]::GetFileName($mf)
        $mBase = [System.IO.Path]::GetFileNameWithoutExtension($mf)
        $mDir  = [System.IO.Path]::GetDirectoryName($mf)
        $jf = Find-Json -Dir $mDir -Name $mName -Base $mBase -Map $SourceDirJsons
        if ($jf) { $PairedJsonByMedia[$mf] = $jf }
    }

    $HashMap = [System.Collections.Generic.Dictionary[string, string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $SameSizeFiles = [System.Collections.Generic.List[object[]]]::new()
    foreach ($kv in $SizeBuckets.GetEnumerator()) {
        if ($kv.Value.Count -gt 1) {
            foreach ($p in $kv.Value) { $SameSizeFiles.Add(@($p, $kv.Key)) }
        }
    }

    if ($SameSizeFiles.Count -gt 0) {
        $hBag = [System.Collections.Concurrent.ConcurrentBag[object[]]]::new()
        Run-Batches -Items $SameSizeFiles -BatchSize 150 -ExtraArgs @($hBag) -Pool $SharedPool -Block {
            param($chunk, $bag)
            $sha = [System.Security.Cryptography.SHA256]::Create()
            $sampleSize = 65536
            $buf = New-Object byte[] ($sampleSize * 2)
            $seqOpt = [System.IO.FileOptions]::SequentialScan
            $edgeGroups = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[string]]]::new([System.StringComparer]::Ordinal)
            try {
                foreach ($entry in $chunk) {
                    $p = [string]$entry[0]; $len = [long]$entry[1]
                    try {
                        $ek = if ($len -le ($sampleSize * 2)) {
                            $fs = [System.IO.FileStream]::new($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read, 131072, $seqOpt)
                            try { "$len`:" + ([System.BitConverter]::ToString($sha.ComputeHash($fs))).Replace("-", "") }
                            finally { $fs.Dispose() }
                        } else {
                            $fs = [System.IO.FileStream]::new($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read, 131072, $seqOpt)
                            try {
                                $null = $fs.Read($buf, 0, $sampleSize)
                                $fs.Seek(-$sampleSize, [System.IO.SeekOrigin]::End) | Out-Null
                                $null = $fs.Read($buf, $sampleSize, $sampleSize)
                                "$len`:" + ([System.BitConverter]::ToString($sha.ComputeHash($buf))).Replace("-", "")
                            } finally { $fs.Dispose() }
                        }
                        $egList = $null
                        if (-not $edgeGroups.TryGetValue($ek, [ref]$egList)) {
                            $egList = [System.Collections.Generic.List[string]]::new()
                            $edgeGroups[$ek] = $egList
                        }
                        $egList.Add($p)
                    } catch {}
                }
                foreach ($eg in $edgeGroups.Values) {
                    if ($eg.Count -gt 1) {
                        foreach ($p in $eg) {
                            try {
                                $fs = [System.IO.FileStream]::new($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read, 131072, $seqOpt)
                                try {
                                    $fullHash = ([System.BitConverter]::ToString($sha.ComputeHash($fs))).Replace("-", "")
                                    $bag.Add(@($p, $fullHash))
                                } finally { $fs.Dispose() }
                            } catch {}
                        }
                    }
                }
            } finally { $sha.Dispose() }
        }
        foreach ($pair in $hBag) { $HashMap[$pair[0]] = $pair[1] }
    }

    $ClaimedHashes = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($tf in $TopFiles) {
        $h = $null
        if ($HashMap.TryGetValue($tf, [ref]$h) -and -not [string]::IsNullOrEmpty($h)) { [void]$ClaimedHashes.Add($h) }
    }

    $DestIndexCache = [System.Collections.Generic.Dictionary[string, int]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $Moved = 0; $DuplicatesRemoved = 0; $Renamed = 0; $FlattenErrors = 0
    $ActiveSidecars = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $MovedMediaToSidecar = [System.Collections.Generic.Dictionary[string, string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $DryRunPlannedMedia = [System.Collections.Generic.List[string]]::new()

    for ($i = 0; $i -lt $NestedMediaFiles.Count; $i++) {
        $srcFile = $NestedMediaFiles[$i]
        $fName = [System.IO.Path]::GetFileName($srcFile)
        try {
            $h = $null
            if ($HashMap.TryGetValue($srcFile, [ref]$h) -and -not [string]::IsNullOrEmpty($h)) {
                if ($ClaimedHashes.Contains($h)) {
                    $DuplicatesRemoved++
                    if (-not $DryRun) { [System.IO.File]::Delete($srcFile) }
                    continue
                }
                [void]$ClaimedHashes.Add($h)
            }
            $dstFile = Get-UniqueDestPath -TargetFolder $QuotaDir -FileName $fName -IndexCache $DestIndexCache
            if ([System.IO.Path]::GetFileName($dstFile) -ne $fName) { $Renamed++ }
            $Moved++

            $origJson = $null
            $hasOrigJson = $PairedJsonByMedia.TryGetValue($srcFile, [ref]$origJson)
            $dstJson = $null
            if ($hasOrigJson) {
                $dstJson = Get-UniqueDestPath -TargetFolder $QuotaDir -FileName ([System.IO.Path]::GetFileName($origJson)) -IndexCache $DestIndexCache
                [void]$ActiveSidecars.Add($origJson)
            }

            if ($DryRun) {
                $DryRunPlannedMedia.Add($srcFile)
                if ($hasOrigJson) { $MovedMediaToSidecar[$srcFile] = $origJson }
            } else {
                [System.IO.File]::Move($srcFile, $dstFile)
                if ($hasOrigJson) {
                    try {
                        [System.IO.File]::Move($origJson, $dstJson)
                        $MovedMediaToSidecar[$dstFile] = $dstJson
                    } catch [System.IO.FileNotFoundException] {}
                }
            }
        } catch {
            $FlattenErrors++
            Write-Host "ERR flattening $fName : $($_.Exception.Message)" -ForegroundColor Red
        }
    }

    if (-not $DryRun) {
        foreach ($nj in $NestedJsonFiles) {
            if (-not $ActiveSidecars.Contains($nj)) {
                try { [System.IO.File]::Delete($nj) } catch {}
            }
        }
    }

    $PrunedDirs = 0
    foreach ($tree in $SourceTrees) { $PrunedDirs += Remove-EmptyDirs -RootPath $tree -IsDryRun $DryRun }

    Write-Progress -Activity "Quota Pipeline" -Status "Matching JSONs & filename dates..." -PercentComplete 38

    $DirJsons = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[object[]]]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $MediaFiles = [System.Collections.Generic.List[string]]::new()

    foreach ($fp in [System.IO.Directory]::EnumerateFiles($QuotaDir, "*", [System.IO.SearchOption]::TopDirectoryOnly)) {
        $n = [System.IO.Path]::GetFileName($fp)
        if ($n -like "*_exiftool_tmp*" -or $n.EndsWith(".zip", [System.StringComparison]::OrdinalIgnoreCase)) { continue }
        if ($n.EndsWith(".json", [System.StringComparison]::OrdinalIgnoreCase)) {
            $b = $null
            if (-not $DirJsons.TryGetValue($QuotaDir, [ref]$b)) { $b = [System.Collections.Generic.List[object[]]]::new(); $DirJsons[$QuotaDir] = $b }
            $b.Add(@($fp, $n))
        } else {
            $MediaFiles.Add($fp)
        }
    }

    if ($DryRun -and $DryRunPlannedMedia.Count -gt 0) {
        foreach ($dm in $DryRunPlannedMedia) {
            $MediaFiles.Add($dm)
            $d = [System.IO.Path]::GetDirectoryName($dm)
            if (-not $DirJsons.ContainsKey($d)) {
                $dList = [System.Collections.Generic.List[object[]]]::new()
                foreach ($jfp in [System.IO.Directory]::EnumerateFiles($d, "*.json", [System.IO.SearchOption]::TopDirectoryOnly)) {
                    $dList.Add(@($jfp, [System.IO.Path]::GetFileName($jfp)))
                }
                $DirJsons[$d] = $dList
            }
        }
    }

    if ($MediaFiles.Count -eq 0) {
        Write-Host "No media files found in $QuotaDir." -ForegroundColor Yellow
        return
    }

    $Matched = [System.Collections.Generic.Dictionary[string, string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $FilenameDates = [System.Collections.Generic.Dictionary[string, datetime]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $UniqueJsons = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)

    foreach ($mf in $MediaFiles) {
        $mName = [System.IO.Path]::GetFileName($mf)
        $fnDt = Get-DateFromFilename -FileName $mName
        if ($null -ne $fnDt) { $FilenameDates[$mf] = $fnDt }

        $jf = $null
        if (-not $MovedMediaToSidecar.TryGetValue($mf, [ref]$jf)) {
            $jf = Find-Json -Dir ([System.IO.Path]::GetDirectoryName($mf)) -Name $mName -Base ([System.IO.Path]::GetFileNameWithoutExtension($mf)) -Map $DirJsons
        }
        if ($jf) { $Matched[$mf] = $jf; [void]$UniqueJsons.Add($jf) }
    }

    $TsMap = [System.Collections.Concurrent.ConcurrentDictionary[string, object]]::new([System.StringComparer]::OrdinalIgnoreCase)
    if ($UniqueJsons.Count -gt 0) {
        Write-Progress -Activity "Quota Pipeline" -Status "Parsing $($UniqueJsons.Count) JSON sidecars..." -PercentComplete 48
        $jsonArr = @($UniqueJsons)
        Run-Batches -Items $jsonArr -BatchSize 350 -ExtraArgs @($TsMap, $JsonTsRegex) -Pool $SharedPool -Block {
            param($chunk, $map, $rx)
            foreach ($p in $chunk) {
                try {
                    $raw = [System.IO.File]::ReadAllText($p, [System.Text.Encoding]::UTF8)
                    $m = $rx.Match($raw)
                    if ($m.Success) {
                        $ts = [long]$m.Groups[1].Value
                        $map[$p] = if ($ts -gt 0) { $ts } else { $null }
                    } else {
                        $ts = [long](($raw | ConvertFrom-Json).photoTakenTime.timestamp)
                        $map[$p] = if ($ts -gt 0) { $ts } else { $null }
                    }
                } catch { $map[$p] = $null }
            }
        }
    }

    $Ready = [System.Collections.Generic.List[hashtable]]::new($MediaFiles.Count)
    $FallbackItems = [System.Collections.Generic.List[hashtable]]::new()
    $Skipped = 0
    $FromFnCount = 0
    $FromJsonCount = 0

    foreach ($mf in $MediaFiles) {
        $mName = [System.IO.Path]::GetFileName($mf)
        $hasFn = $FilenameDates.ContainsKey($mf)
        $fnDt = if ($hasFn) { $FilenameDates[$mf] } else { $null }
        $jf = $null
        $hasJson = $Matched.TryGetValue($mf, [ref]$jf)
        $jsonValid = $false; $jsonDt = $null

        if ($hasJson) {
            $tsVal = $null
            if ($TsMap.TryGetValue($jf, [ref]$tsVal) -and $null -ne $tsVal) {
                $jsonDt = ([DateTimeOffset]::FromUnixTimeSeconds([long]$tsVal)).ToLocalTime().DateTime
                $jsonValid = $true
            }
        }

        if ($hasFn) {
            $FromFnCount++
            $Ready.Add(@{ MediaPath = $mf; MediaName = $mName; JsonPath = if ($hasJson) { $jf } else { $null }; Dt = $fnDt; FromJson = $hasJson; FromFn = $true; FromEmbedded = $false })
        } elseif ($jsonValid) {
            $FromJsonCount++
            $Ready.Add(@{ MediaPath = $mf; MediaName = $mName; JsonPath = $jf; Dt = $jsonDt; FromJson = $true; FromFn = $false; FromEmbedded = $false })
        } elseif ($hasJson -and -not $jsonValid) {
            $Skipped++; Write-Host "SKIP (bad JSON, no filename date): $mName" -ForegroundColor Yellow
        } else {
            $FallbackItems.Add(@{ MediaPath = $mf; MediaName = $mName; JsonPath = $null; Dt = $null; FromJson = $false; FromFn = $false; FromEmbedded = $true })
        }
    }

    $ToReadMeta = [System.Collections.Generic.List[string]]::new()
    if ($ReadEmbeddedForNoJson -and (-not $DryRun -or -not $SkipEmbeddedReadInDryRun)) {
        foreach ($fb in $FallbackItems) { $ToReadMeta.Add($fb.MediaPath) }
    }
    if ($VerifyFilenameVsMetadata -and $null -ne $ExifSession) {
        foreach ($rd in $Ready) { if ($rd.FromFn) { $ToReadMeta.Add($rd.MediaPath) } }
    }

    $EmbeddedMap = [System.Collections.Generic.Dictionary[string, datetime]]::new([System.StringComparer]::OrdinalIgnoreCase)

    if ($ToReadMeta.Count -gt 0 -and $null -ne $ExifSession) {
        for ($i = 0; $i -lt $ToReadMeta.Count; $i += $ReadChunkSize) {
            $end = [Math]::Min($i + $ReadChunkSize - 1, $ToReadMeta.Count - 1)
            $pct = 55 + [int](((($end + 1) / $ToReadMeta.Count)) * 12)
            Write-Progress -Activity "Quota Pipeline" -Status "Checking embedded fallback metadata ($($end + 1)/$($ToReadMeta.Count))..." -PercentComplete $pct
            $lines = [System.Collections.Generic.List[string]]@("-charset", "filename=UTF8", "-json", "-fast2", "-m", "-d", "%Y:%m:%d %H:%M:%S", "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate", "-ModifyDate")
            for ($k = $i; $k -le $end; $k++) { $lines.Add($ToReadMeta[$k]) }
            $raw = $ExifSession.ExecuteArgs($lines.ToArray())
            if (-not [string]::IsNullOrWhiteSpace($raw)) {
                try {
                    foreach ($r in ($raw | ConvertFrom-Json)) {
                        $v = if ($r.DateTimeOriginal) { $r.DateTimeOriginal } elseif ($r.CreateDate) { $r.CreateDate } elseif ($r.MediaCreateDate) { $r.MediaCreateDate } elseif ($r.TrackCreateDate) { $r.TrackCreateDate } else { $r.ModifyDate }
                        if ($v -and $r.SourceFile) {
                            try { $EmbeddedMap[$r.SourceFile] = [datetime]::ParseExact(([string]$v).Trim(), "yyyy:MM:dd HH:mm:ss", $null) } catch {}
                        }
                    }
                } catch {}
            }
        }
    }

    $FromEmbeddedCount = 0
    foreach ($fb in $FallbackItems) {
        $embDt = [datetime]::MinValue
        if ($EmbeddedMap.TryGetValue($fb.MediaPath, [ref]$embDt)) {
            $fb.Dt = $embDt
            $FromEmbeddedCount++
            $Ready.Add($fb)
        } else {
            $Skipped++
            if (-not ($DryRun -and $SkipEmbeddedReadInDryRun)) {
                Write-Host "SKIP (no JSON, filename date, or embedded date): $($fb.MediaName)" -ForegroundColor Yellow
            }
        }
    }

    $MetaWritten = 0; $OsSynced = 0; $JsonRemoved = 0

    if ($Ready.Count -gt 0) {
        Write-Progress -Activity "Quota Pipeline" -Status "Burning dates into metadata ($($Ready.Count) files)..." -PercentComplete 72
        $byDate = [System.Collections.Generic.Dictionary[string, System.Collections.Generic.List[hashtable]]]::new()

        foreach ($item in $Ready) {
            $embDt = [datetime]::MinValue
            $alreadyMatches = $SkipExifIfAlreadyMatches -and $EmbeddedMap.TryGetValue($item.MediaPath, [ref]$embDt) -and ($embDt -eq $item.Dt)
            if ($alreadyMatches) { continue }

            $k = $item.Dt.ToString("yyyy:MM:dd HH:mm:ss")
            $bucket = $null
            if (-not $byDate.TryGetValue($k, [ref]$bucket)) { $bucket = [System.Collections.Generic.List[hashtable]]::new(); $byDate[$k] = $bucket }
            $bucket.Add($item)
            $MetaWritten++
        }

        if ($byDate.Count -gt 0 -and -not $DryRun -and $null -ne $ExifSession) {
            Invoke-ExifWriteGroups -DateBuckets $byDate -Session $ExifSession -PhotoChunkSize $WriteChunkSize -VideoChunkSize $VideoWriteChunkSize -IncludeVideos $BurnVideoMetadata -VideoExts $VideoExtSet
            Clear-ExifTemp -RootDir $QuotaDir
        }

        Write-Progress -Activity "Quota Pipeline" -Status "Setting OS dates & removing JSONs..." -PercentComplete 88
        $queue = [System.Collections.Queue]::Synchronized([System.Collections.Queue]::new())

        Run-Batches -Items $Ready -BatchSize 350 -ExtraArgs @($queue, $DryRun) -Pool $SharedPool -Block {
            param($chunk, $q, $isDry)
            foreach ($it in $chunk) {
                try {
                    $p = $it.MediaPath; $targetDt = $it.Dt
                    $del = $false
                    if (-not $isDry) {
                        [System.IO.File]::SetCreationTime($p, $targetDt)
                        [System.IO.File]::SetLastWriteTime($p, $targetDt)
                        if ($it.FromJson -and $it.JsonPath) {
                            try {
                                [System.IO.File]::Delete($it.JsonPath)
                                $del = $true
                            } catch [System.IO.FileNotFoundException] {}
                        }
                    } elseif ($it.FromJson -and $it.JsonPath) {
                        $del = $true
                    }
                    $q.Enqueue(@{ Ok = $true; Del = $del; Name = $it.MediaName })
                } catch {
                    $q.Enqueue(@{ Ok = $false; Del = $false; Name = $it.MediaName; Err = $_.Exception.Message })
                }
            }
        }

        while ($queue.Count -gt 0) {
            $r = $queue.Dequeue()
            if (-not $r.Ok) {
                $Skipped++
                Write-Host "SKIP ($($r.Err)): $($r.Name)" -ForegroundColor Red
            } else {
                $OsSynced++
                if ($r.Del) { $JsonRemoved++ }
            }
        }
    }

    if ($DeleteProcessedZips -and $ZipErrors -eq 0 -and $ExtractedZips.Count -gt 0 -and -not $DryRun) {
        foreach ($zf in $ExtractedZips) {
            try { if ([System.IO.File]::Exists($zf)) { [System.IO.File]::Delete($zf) } } catch {}
        }
    }

    Write-Host "`nZips extracted: $ZipsExtracted (err: $ZipErrors) | Moved: $Moved | Duplicates removed: $DuplicatesRemoved | Collisions renamed: $Renamed | Empty dirs pruned: $PrunedDirs" -ForegroundColor Green
    Write-Host "Dates resolved -> Filename: $FromFnCount | JSON: $FromJsonCount | Embedded: $FromEmbeddedCount | Meta written: $MetaWritten | OS synced: $OsSynced | JSONs removed: $JsonRemoved | Skipped: $Skipped" -ForegroundColor Cyan

    if ($RunDryFirstThenLive -and -not $DryRunOnly) {
        $goLive = Read-Host "`nDry run complete. Run full live pass now? [y/N]"
        if ($null -ne $goLive -and $goLive.Trim().ToLowerInvariant() -in @("y", "yes")) {
            $launchLiveAfterExit = $true
        }
    }
} finally {
    Write-Progress -Activity "Quota Pipeline" -Completed
    if ($null -ne $ExifSession) {
        $ExifSession.Dispose()
    }
    Clear-ExifTemp -RootDir $QuotaDir
    if ($null -ne $SharedPool) {
        $SharedPool.Close()
        $SharedPool.Dispose()
    }
}

if ($launchLiveAfterExit) {
    Write-Host "`nStarting full live pass..." -ForegroundColor Magenta
    $burnFlag = if ($BurnVideoMetadata) { "y" } else { "n" }
    & $MyInvocation.MyCommand.Path -QuotaDirOverride $QuotaDir -ForcedMode "2" -ForcedBurnVideos $burnFlag
}
