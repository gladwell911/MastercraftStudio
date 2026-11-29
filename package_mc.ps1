param(
    [string]$DistPath = "D:\code\cx",
    [string]$WorkPath = ".dev\build\pyinstaller",
    [string]$SpecPath = "zgwd.spec",
    [string]$PythonExe = ".venv\Scripts\python.exe",
    [switch]$BuildOnly,
    [switch]$ShowErrorDialog
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Enter-PackageLock {
    param([string]$Path)
    $normalizedPath = [IO.Path]::GetFullPath($Path).TrimEnd('\').ToUpperInvariant()
    $sha256 = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($sha256.ComputeHash([Text.Encoding]::UTF8.GetBytes($normalizedPath))) }
    finally { $sha256.Dispose() }

    $mutex = [Threading.Mutex]::new($false, "Global\MC.Package.$key")
    $acquired = $false
    try {
        try { $acquired = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw "Another MC packaging instance is using: $Path" }
        return $mutex
    } finally {
        if (-not $acquired) { $mutex.Dispose() }
    }
}

function Assert-PackageChild {
    param([string]$Root, [string]$Path)
    $rootPath = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $childPath = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    if (-not $childPath.StartsWith($rootPath + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to change a path outside package output: $childPath"
    }
}

function Remove-PackageNode {
    param([string]$Root, [string]$Path)
    Assert-PackageChild -Root $Root -Path $Path
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -eq $item) { return }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        # Directory.Delete removes the junction/symlink node without visiting its target.
        if ($item.PSIsContainer) { [IO.Directory]::Delete($item.FullName) }
        else { [IO.File]::Delete($item.FullName) }
        return
    }
    if ($item.PSIsContainer) {
        foreach ($child in Get-ChildItem -LiteralPath $item.FullName -Force) {
            Remove-PackageNode -Root $Root -Path $child.FullName
        }
        $item.Attributes = [IO.FileAttributes]::Normal
        Remove-Item -LiteralPath $item.FullName -Force
    } else {
        $item.Attributes = [IO.FileAttributes]::Normal
        Remove-Item -LiteralPath $item.FullName -Force
    }
}

function Assert-NoBundledKimi {
    param([string]$Directory, [string]$PackagePath, [switch]$PreservedData)
    foreach ($entry in Get-ChildItem -LiteralPath $Directory -Force) {
        if ($entry.Name -in @('kimi.exe', 'kimi')) {
            if (-not $entry.PSIsContainer -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Unexpected bundled Kimi CLI: $($entry.FullName)"
            }
        }
        if ($entry.PSIsContainer -and -not ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            if ($PreservedData -and $Directory -eq (Join-Path $PackagePath '_internal') -and $entry.Name -in @('.codex-home', 'history')) {
                continue
            }
            Assert-NoBundledKimi -Directory $entry.FullName -PackagePath $PackagePath -PreservedData:$PreservedData
        }
    }
}

function Assert-PackageArtifacts {
    param([string]$PackagePath, [switch]$PreservedData)
    foreach ($relativePath in @(
        'mc.exe'
        'mc_worker.exe'
        '_internal\nats-server\nats-server.exe'
        '_internal\assets\chat_title_rules.json'
        '_internal\assets\codex-skills\mc-browser-open\SKILL.md'
        '_internal\sound\start mc.wav'
    )) {
        $artifact = Join-Path $PackagePath $relativePath
        $item = Get-Item -LiteralPath $artifact -Force -ErrorAction SilentlyContinue
        if ($null -eq $item -or $item.PSIsContainer -or $item.Length -eq 0 -or
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Required package artifact missing or invalid: $artifact"
        }
    }
    Assert-NoBundledKimi -Directory $PackagePath -PackagePath $PackagePath -PreservedData:$PreservedData
}

function Copy-PackageTree {
    param([string]$Source, [string]$Target, [string]$PackageRoot, [string]$PublishedNatsPath)
    foreach ($entry in Get-ChildItem -LiteralPath $Source -Force) {
        if ($entry.Name -in @('.codex-home', 'history', '.dev', 'tests', 'test', 'screenshots', 'screenshot', 'reverse-engineering', 'reverse_engineering', 'apktool', 'jadx', 'android-reverse', 'jetstream', '.git', '.pytest_cache', '_bmad-output', 'app_state.json', 'remote_machine.json') -or
            $entry.Name -like '.codex-home-*' -or $entry.Name -like '*.db-wal' -or $entry.Name -like '*.db-shm' -or $entry.Name -like '*.sqlite-wal' -or $entry.Name -like '*.sqlite-shm' -or $entry.Name -like '*.sqlite3-wal' -or $entry.Name -like '*.sqlite3-shm' -or
            $entry.Extension -in @('.apk', '.aab', '.log', '.db', '.sqlite', '.sqlite3')) { continue }
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Unexpected link in built package: $($entry.FullName)"
        }
        $destination = Join-Path $Target $entry.Name
        if ($destination -eq $PublishedNatsPath) { continue }
        Assert-PackageChild -Root $PackageRoot -Path $destination
        $existing = Get-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
        if ($null -ne $existing -and (($existing.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                $existing.PSIsContainer -ne $entry.PSIsContainer)) {
            Remove-PackageNode -Root $PackageRoot -Path $destination
        }
        if ($entry.PSIsContainer) {
            New-Item -ItemType Directory -Path $destination -Force | Out-Null
            Copy-PackageTree -Source $entry.FullName -Target $destination -PackageRoot $PackageRoot -PublishedNatsPath $PublishedNatsPath
        } else {
            Copy-Item -LiteralPath $entry.FullName -Destination $destination -Force
        }
    }
}

function Request-HiddenMcClose {
    param([int]$ProcessId)
    if (-not ('McPackageWindow' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class McPackageWindow {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string windowClass, string title);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool PostMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    public static bool RequestClose(uint targetProcess) {
        IntPtr window = IntPtr.Zero;
        const string title = "\u795e\u5320\u5de5\u574a";
        while ((window = FindWindowEx(IntPtr.Zero, window, null, title)) != IntPtr.Zero) {
            uint process;
            GetWindowThreadProcessId(window, out process);
            if (process == targetProcess)
                return PostMessage(window, 0x0010, IntPtr.Zero, IntPtr.Zero);
        }
        return false;
    }
}
'@
    }
    return [McPackageWindow]::RequestClose($ProcessId)
}

function Get-RegularPackageFile {
    param([string]$PackagePath, [string]$RelativePath)
    $path = $PackagePath
    foreach ($part in $RelativePath.Split('\')) {
        $path = Join-Path $path $part
        $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if ($null -eq $item -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return }
    }
    if (-not $item.PSIsContainer) { return $item }
}

function Close-PackageProcesses {
    param([string]$PackagePath)
    $guiPath = Join-Path $PackagePath 'mc.exe'
    foreach ($process in Get-Process -Name 'mc' -ErrorAction SilentlyContinue) {
        if ($process.Path -ne $guiPath -or -not (Get-RegularPackageFile -PackagePath $PackagePath -RelativePath 'mc.exe')) { continue }
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while (-not $process.HasExited -and $timer.ElapsedMilliseconds -lt 20000) {
            $process.Refresh()
            if ($process.CloseMainWindow() -or (Request-HiddenMcClose -ProcessId $process.Id)) {
                $remaining = [Math]::Max(0, (20000 - [int]$timer.ElapsedMilliseconds))
                $null = $process.WaitForExit($remaining)
                break
            }
            Start-Sleep -Milliseconds 100
        }
        if (-not $process.HasExited) {
            throw "MC process $($process.Id) did not complete its normal shutdown within 20 seconds: $guiPath"
        }
    }

    $workerPath = Join-Path $PackagePath 'mc_worker.exe'
    foreach ($process in Get-Process -Name 'mc_worker' -ErrorAction SilentlyContinue) {
        if ($process.Path -ne $workerPath -or $process.HasExited -or
            -not (Get-RegularPackageFile -PackagePath $PackagePath -RelativePath 'mc_worker.exe')) { continue }
        Stop-Process -InputObject $process
        if (-not $process.WaitForExit(5000)) {
            throw "MC worker process $($process.Id) did not exit: $workerPath"
        }
    }

    # Closing MC usually stops its managed broker. Handle an exact-path leftover.
    $relativePath = '_internal\nats-server\nats-server.exe'
    $natsPath = Join-Path $PackagePath $relativePath
    foreach ($process in Get-Process -Name 'nats-server' -ErrorAction SilentlyContinue) {
        if ($process.Path -ne $natsPath -or $process.HasExited -or
            -not (Get-RegularPackageFile -PackagePath $PackagePath -RelativePath $relativePath)) { continue }
        try {
            $service = Get-CimInstance -ClassName Win32_Service -Filter "ProcessId=$($process.Id)"
            if ($service) { continue }
            Stop-Process -InputObject $process
            if (-not $process.WaitForExit(5000)) {
                Write-Warning "NATS process $($process.Id) is still running. Checking its installed binary."
            }
        } catch {
            Write-Warning "Could not stop NATS process $($process.Id). Checking its installed binary. $($_.Exception.Message)"
        }
    }
}

function Remove-RetiredNatsFile {
    param([string]$Path)
    try { [IO.File]::Delete($Path) }
    catch [IO.IOException], [UnauthorizedAccessException] {
        Write-Warning "The retired NATS file is still in use: $Path"
    }
}

function Publish-ExistingPackageNats {
    param([string]$BuiltPackage, [string]$Target)
    $relativePath = '_internal\nats-server\nats-server.exe'
    $installedFile = Get-RegularPackageFile -PackagePath $Target -RelativePath $relativePath
    if ($null -eq $installedFile) { return $false }
    $stagedFile = Get-RegularPackageFile -PackagePath $BuiltPackage -RelativePath $relativePath
    if ($null -eq $stagedFile) { throw "Missing or linked NATS file in built package: $relativePath" }
    $installed = $installedFile.FullName
    $staged = $stagedFile.FullName

    foreach ($retired in (Get-ChildItem -LiteralPath $installedFile.DirectoryName -File -Force -Filter 'nats-server.exe.mc-retired-*')) {
        if ($retired.Name -match '^nats-server\.exe\.mc-retired-[0-9a-f]{32}$' -and
            -not ($retired.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-RetiredNatsFile -Path $retired.FullName
        }
    }

    $stagedHash = (Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash
    $installedHash = $null
    $installedStream = $null
    try { $installedStream = [IO.File]::OpenRead($installed) }
    catch [IO.IOException], [UnauthorizedAccessException] {
        # A file held without read sharing may still support a rename.
        Write-Verbose "Could not hash existing NATS file: $($_.Exception.Message)"
    }
    if ($null -ne $installedStream) {
        try { $installedHash = (Get-FileHash -InputStream $installedStream -Algorithm SHA256).Hash }
        finally { $installedStream.Dispose() }
    }
    if ($installedHash -eq $stagedHash) { return $true }

    $suffix = [Guid]::NewGuid().ToString('N')
    $prepared = "$installed.mc-new-$suffix"
    $previous = "$installed.mc-retired-$suffix"
    try {
        [IO.File]::Copy($staged, $prepared)
        [IO.File]::Move($installed, $previous)
        try {
            [IO.File]::Move($prepared, $installed)
        } catch {
            try { [IO.File]::Move($previous, $installed) }
            catch { throw "Could not restore the previous NATS binary at $installed. It remains at ${previous}. $($_.Exception.Message)" }
            throw
        }
        Remove-RetiredNatsFile -Path $previous
    } catch {
        throw "Could not replace the installed NATS binary before package update: $installed. $($_.Exception.Message)"
    } finally {
        Remove-RetiredNatsFile -Path $prepared
    }
    return $true
}

function Update-PackageOutput {
    param([string]$BuiltPackage, [string]$Target, [switch]$NatsPublished)
    New-Item -ItemType Directory -Path $Target -Force | Out-Null
    $internal = Join-Path $Target '_internal'
    $internalItem = Get-Item -LiteralPath $internal -Force -ErrorAction SilentlyContinue
    if ($null -ne $internalItem) {
        if (($internalItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or -not $internalItem.PSIsContainer) {
            Remove-PackageNode -Root $Target -Path $internal
        } else {
            foreach ($entry in Get-ChildItem -LiteralPath $internal -Force) {
                if ($entry.Name -notin @('.codex-home', 'history') -and -not ($NatsPublished -and $entry.Name -eq 'nats-server')) {
                    Remove-PackageNode -Root $Target -Path $entry.FullName
                }
            }
        }
    }
    $publishedPath = if ($NatsPublished) { Join-Path $Target '_internal\nats-server\nats-server.exe' }
    Copy-PackageTree -Source $BuiltPackage -Target $Target -PackageRoot $Target -PublishedNatsPath $publishedPath
}

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$resolvedPythonExe = if ([IO.Path]::IsPathRooted($PythonExe)) { $PythonExe } else { Join-Path $repoRoot $PythonExe }
$resolvedSpecPath = if ([IO.Path]::IsPathRooted($SpecPath)) { $SpecPath } else { Join-Path $repoRoot $SpecPath }
$resolvedWorkPath = if ([IO.Path]::IsPathRooted($WorkPath)) { $WorkPath } else { Join-Path $repoRoot $WorkPath }
$resolvedDistPath = [IO.Path]::GetFullPath($DistPath)
$stagingPath = $null
$finalPackage = Join-Path $resolvedDistPath 'mc'
$exitCode = 1
$preparingOccupiedFiles = $false
$packageLocks = @()

Push-Location $repoRoot
try {
    if (Test-IsAdministrator) {
        throw 'Run package_mc.ps1 from a non-admin PowerShell session.'
    }
    if (-not (Test-Path -LiteralPath $resolvedPythonExe -PathType Leaf)) {
        throw "Python interpreter not found: $resolvedPythonExe"
    }
    if (-not (Test-Path -LiteralPath $resolvedSpecPath -PathType Leaf)) {
        throw "Spec file not found: $resolvedSpecPath"
    }
    $natsSource = Join-Path $repoRoot "tools\nats-server\nats-server.exe"
    if (-not (Test-Path -LiteralPath $natsSource -PathType Leaf) -or (Get-Item -LiteralPath $natsSource).Length -eq 0) {
        throw "Required NATS server missing: $natsSource"
    }
    $packageLocks += (Enter-PackageLock -Path $resolvedWorkPath)
    $packageLocks += (Enter-PackageLock -Path $finalPackage)
    $stagingPath = Join-Path $resolvedWorkPath ('.mc-build-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stagingPath -Force | Out-Null
    & $resolvedPythonExe -m PyInstaller -y --clean --distpath $stagingPath --workpath $resolvedWorkPath $resolvedSpecPath
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
    $builtPackage = Join-Path $stagingPath 'mc'
    Assert-PackageArtifacts -PackagePath $builtPackage
    Assert-PackageChild -Root $resolvedDistPath -Path $finalPackage
    $existing = Get-Item -LiteralPath $finalPackage -Force -ErrorAction SilentlyContinue
    if ($null -ne $existing -and ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Package output must not be a directory link: $finalPackage"
    }
    $preparingOccupiedFiles = $true
    Close-PackageProcesses -PackagePath $finalPackage
    $natsPublished = Publish-ExistingPackageNats -BuiltPackage $builtPackage -Target $finalPackage
    $preparingOccupiedFiles = $false
    Update-PackageOutput -BuiltPackage $builtPackage -Target $finalPackage -NatsPublished:$natsPublished
    Remove-PackageNode -Root $resolvedWorkPath -Path $stagingPath
    Assert-PackageArtifacts -PackagePath $finalPackage -PreservedData
    # Launch once from the final directory, without waiting for the GUI to exit.
    if (-not $BuildOnly) {
        Start-Process -FilePath (Join-Path $finalPackage 'mc.exe') -WorkingDirectory $finalPackage -ErrorAction Stop | Out-Null
    }
    $exitCode = 0
} catch {
    Write-Error -Message $_ -ErrorAction Continue
    if ($preparingOccupiedFiles) {
        $failureLog = Join-Path $resolvedWorkPath 'package-occupancy-error.log'
        "$(Get-Date -Format o) $($_.Exception.Message)" | Set-Content -LiteralPath $failureLog -Encoding UTF8
        Write-Warning "Package update details: $failureLog"
    } elseif ($ShowErrorDialog) {
        Add-Type -AssemblyName System.Windows.Forms
        [void][System.Windows.Forms.MessageBox]::Show($_.Exception.Message, 'MC Packaging', 'OK', 'Error')
    }
} finally {
    try {
        if ($null -ne $stagingPath) { Remove-PackageNode -Root $resolvedWorkPath -Path $stagingPath }
    }
    catch { Write-Error -Message $_ -ErrorAction Continue; $exitCode = 1 }
    foreach ($mutex in $packageLocks) {
        $mutex.ReleaseMutex()
        $mutex.Dispose()
    }
    Pop-Location
}
exit $exitCode
