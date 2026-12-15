<#
.SYNOPSIS
    Builds a self-contained Windows standalone executable (`rollback-control_v1.0.exe`)
    for external users without Python, using an isolated temporary build virtualenv so
    your developer `.venv` and IDE remain completely untouched.

.DESCRIPTION
    Creates/reuses an isolated build venv under $env:TEMP, installs rollback_control
    non-editably, compiles a standalone `--onedir` Windows bundle into `dist\<ExeName>\`,
    renders `docs\USER_MANUAL.md` to a print-ready `USER_MANUAL.pdf`, bundles a
    ready-to-share ZIP (`<ExeName>.exe`, `_internal\`, `LICENSE.txt`, `NOTICE.txt`,
    `USER_MANUAL.pdf`, plus `THIRD_PARTY_LICENSES.txt` for enterprise) with
    SHA-256 checksums, and optionally runs a clean-room smoke test on the extracted
    ZIP with Python removed from PATH.

.EXAMPLE
    .\packaging\build_windows_exe.ps1
    Builds `dist\rollback-control_v1.0.exe` (offline SQLite profile) and runs clean-room verification.

.EXAMPLE
    .\packaging\build_windows_exe.ps1 -Profile enterprise
    Builds `dist\rollback-control_v1.0.exe` with PostgreSQL and MySQL drivers bundled.

.EXAMPLE
    .\packaging\build_windows_exe.ps1 -ReuseBuildVenv
    Faster rebuild reusing the temporary build virtualenv in %TEMP%.
#>

[CmdletBinding()]
param(
    [ValidateSet("offline", "enterprise")]
    [string]$Profile = "offline",

    [string]$ExeName = "rollback-control_v1.0",

    [string]$PythonExe = "",

    [string]$BuildVenvDir = "",

    [switch]$ReuseBuildVenv,

    [switch]$SkipInstallDeps,

    [switch]$SkipSmokeTest,

    [switch]$KeepBuildVenv,

    [ValidateSet("Letter", "A4")]
    [string]$PdfPageSize = "Letter",

    [string]$PdfBrowser = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DistDir = Join-Path $RepoRoot "dist"
$BuildDir = Join-Path $RepoRoot "build"
$PyInstallerWorkDir = Join-Path $BuildDir "pyinstaller"
$EntryScript = Join-Path $RepoRoot "packaging\entry.py"

function Resolve-BasePython {
    param([string]$Requested)

    if ($Requested) {
        if (-not (Test-Path $Requested)) {
            throw "Requested -PythonExe not found: $Requested"
        }
        return (Resolve-Path $Requested).Path
    }

    # Prefer the base interpreter recorded in .venv\pyvenv.cfg (never modifies .venv itself)
    $pyvenvCfg = Join-Path $RepoRoot ".venv\pyvenv.cfg"
    if (Test-Path $pyvenvCfg) {
        foreach ($line in Get-Content $pyvenvCfg) {
            if ($line -match '^\s*base-executable\s*=\s*(.+)$') {
                $cand = $Matches[1].Trim()
                if (Test-Path $cand) {
                    return $cand
                }
            }
            if ($line -match '^\s*executable\s*=\s*(.+)$') {
                $cand = $Matches[1].Trim()
                if (Test-Path $cand) {
                    return $cand
                }
            }
        }
    }

    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }

    throw "Could not find a Python 3.12+ interpreter. Pass -PythonExe <path-to-python.exe>."
}

function Invoke-Checked {
    param(
        [string]$FilePath,
        [string[]]$Arguments,
        [string]$Description
    )
    Write-Host "==> $Description" -ForegroundColor Cyan
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @Arguments
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($code -ne 0) {
        throw "Step failed (exit code $code): $Description"
    }
}

$BasePython = Resolve-BasePython -Requested $PythonExe
$PyVersionOut = & $BasePython --version 2>&1
Write-Host "Repository root : $RepoRoot"
Write-Host "Base Python     : $BasePython ($PyVersionOut)"
Write-Host "Build profile   : $Profile"
Write-Host "Output exe name : $ExeName.exe"

if (-not $BuildVenvDir) {
    $BuildVenvDir = Join-Path $env:TEMP "rollback_control_build_venv_$Profile"
}
$BuildPython = Join-Path $BuildVenvDir "Scripts\python.exe"

$createdTempVenv = $false
try {
    if (-not $ReuseBuildVenv -and -not $SkipInstallDeps) {
        if (Test-Path $BuildVenvDir) {
            Write-Host "==> Removing previous temporary build venv: $BuildVenvDir" -ForegroundColor Cyan
            Remove-Item -Recurse -Force $BuildVenvDir
        }
        Invoke-Checked -FilePath $BasePython -Arguments @("-m", "venv", $BuildVenvDir) -Description "Create isolated temporary build venv"
        $createdTempVenv = $true
    } elseif (-not (Test-Path $BuildPython)) {
        Invoke-Checked -FilePath $BasePython -Arguments @("-m", "venv", $BuildVenvDir) -Description "Create isolated temporary build venv"
        $createdTempVenv = $true
    } else {
        Write-Host "==> Reusing isolated build venv: $BuildVenvDir" -ForegroundColor Cyan
    }

    if (-not $SkipInstallDeps) {
        Invoke-Checked -FilePath $BuildPython -Arguments @(
            "-m", "pip", "install", "--no-build-isolation", "--force-reinstall", "--no-deps", $RepoRoot
        ) -Description "Install rollback_control non-editably into isolated build venv"

        if ($Profile -eq "enterprise") {
            # rollback_control is already installed above with --no-deps; install only the [db] driver
            # dependencies as prebuilt wheels without passing --no-build-isolation to third-party builds.
            $PyprojectPath = Join-Path $RepoRoot "pyproject.toml"
            $DbReqs = @(
                & $BuildPython -c "import pathlib, sys, tomllib; print('\n'.join(tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))['project']['optional-dependencies']['db']))" $PyprojectPath
            ) | Where-Object { $_.Trim() -ne "" }
            if ($DbReqs.Count -eq 0) {
                throw "Could not resolve [db] driver requirements from pyproject.toml."
            }
            Invoke-Checked -FilePath $BuildPython -Arguments (
                @("-m", "pip", "install", "--only-binary=:all:") + $DbReqs
            ) -Description "Install optional PostgreSQL & MySQL drivers into isolated build venv"
        }

        & $BuildPython -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
        if ($LASTEXITCODE -ne 0) {
            Invoke-Checked -FilePath $BuildPython -Arguments @(
                "-m", "pip", "install", "pyinstaller"
            ) -Description "Install PyInstaller into isolated build venv"
        }
    } else {
        # Still refresh rollback_control itself from the current repo without network access
        Invoke-Checked -FilePath $BuildPython -Arguments @(
            "-m", "pip", "install", "--no-build-isolation", "--force-reinstall", "--no-deps", $RepoRoot
        ) -Description "Refresh rollback_control non-editably from current repository"
    }

    # Locate installed .dist-info so licenses/{LICENSE,NOTICE} and build_provenance.json are guaranteed inside the frozen bundle
    $DistInfoDir = & $BuildPython -c "import importlib.metadata, pathlib; d = importlib.metadata.distribution('rollback_control'); print(pathlib.Path(str(d._path)).resolve())"
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $DistInfoDir)) {
        throw "Could not locate installed rollback_control .dist-info in isolated build venv."
    }
    $DistInfoName = Split-Path -Leaf $DistInfoDir
    Write-Host "Bundling dist-info: $DistInfoDir -> $DistInfoName"

    # Clean previous dist/build artifacts for this target
    New-Item -ItemType Directory -Force -Path $DistDir, $PyInstallerWorkDir | Out-Null
    $BundleDir = Join-Path $DistDir $ExeName
    $ExePath = Join-Path $BundleDir "$ExeName.exe"
    $InternalDir = Join-Path $BundleDir "_internal"
    if (Test-Path $BundleDir) {
        Remove-Item -Recurse -Force $BundleDir
    }
    $LegacyBareExe = Join-Path $DistDir "$ExeName.exe"
    if (Test-Path $LegacyBareExe) {
        Remove-Item -Force $LegacyBareExe
    }

    $PyInstallerArgs = @(
        "-m", "PyInstaller",
        "--onedir",
        "--clean",
        "--noconfirm",
        "--name", $ExeName,
        "--distpath", $DistDir,
        "--workpath", $PyInstallerWorkDir,
        "--specpath", $BuildDir,
        "--copy-metadata", "rollback_control",
        "--add-data", "${DistInfoDir};${DistInfoName}",
        "--collect-data", "rollback_control.defaults",
        "--hidden-import", "rollback_control.__main__"
    )

    if ($Profile -eq "enterprise") {
        $PyInstallerArgs += @(
            "--hidden-import", "rollback_control.storage.postgres_engine",
            "--hidden-import", "rollback_control.storage.mysql_engine",
            "--collect-all", "psycopg",
            "--collect-all", "psycopg_binary",
            "--collect-all", "psycopg_pool",
            "--collect-all", "pymysql",
            "--collect-all", "dbutils",
            "--collect-all", "cryptography"
        )
    }

    $PyInstallerArgs += $EntryScript

    Invoke-Checked -FilePath $BuildPython -Arguments $PyInstallerArgs -Description "Compile standalone Windows bundle ($ExeName.exe + _internal\)"

    if (-not (Test-Path $ExePath)) {
        throw "Expected executable not found after PyInstaller build: $ExePath"
    }
    if (-not (Test-Path $InternalDir)) {
        throw "Expected PyInstaller _internal directory not found after build: $InternalDir"
    }

    # Package ready-to-share ZIP bundle with <ExeName>.exe, _internal\, LICENSE.txt, NOTICE.txt, and USER_MANUAL.pdf
    $ZipName = "${ExeName}-windows-x64-${Profile}.zip"
    $ZipPath = Join-Path $DistDir $ZipName
    $StageDir = Join-Path $BuildDir "release_stage_${ExeName}_${Profile}"
    if (Test-Path $StageDir) {
        Remove-Item -Recurse -Force $StageDir
    }
    New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

    Copy-Item -Path (Join-Path $BundleDir "*") -Destination $StageDir -Recurse -Force

    # Stage MIT LICENSE and NOTICE verbatim as Windows-friendly .txt files (UTF-8 without BOM, CRLF)
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    foreach ($legalName in @("LICENSE", "NOTICE")) {
        $srcLegal = Join-Path $RepoRoot $legalName
        if (-not (Test-Path $srcLegal)) {
            throw "Required legal artifact missing at repository root: $srcLegal"
        }
        $rawText = [System.IO.File]::ReadAllText($srcLegal, [System.Text.Encoding]::UTF8)
        $crlfText = ($rawText -replace "`r`n", "`n") -replace "`n", "`r`n"
        [System.IO.File]::WriteAllText((Join-Path $StageDir "${legalName}.txt"), $crlfText, $Utf8NoBom)
    }

    # Enterprise builds redistribute third-party database drivers: ship their full license texts (incl. LGPL/GPL).
    $RequiredZipEntries = @("$ExeName.exe", "LICENSE.txt", "NOTICE.txt", "USER_MANUAL.pdf")
    if ($Profile -eq "enterprise") {
        Invoke-Checked -FilePath $BuildPython -Arguments @(
            (Join-Path $RepoRoot "packaging\third_party_licenses.py"),
            "--output", (Join-Path $StageDir "THIRD_PARTY_LICENSES.txt"),
            "--crlf"
        ) -Description "Generate THIRD_PARTY_LICENSES.txt from the bundled driver distributions"
        $RequiredZipEntries += "THIRD_PARTY_LICENSES.txt"
    }

    # Render docs/USER_MANUAL.md into a standalone professional USER_MANUAL.pdf
    $ManualMdPath = Join-Path $RepoRoot "docs\USER_MANUAL.md"
    $ManualPdfPath = Join-Path $StageDir "USER_MANUAL.pdf"
    $PdfRenderer = Join-Path $RepoRoot "packaging\render_manual_pdf.py"
    if (-not (Test-Path $ManualMdPath)) {
        throw "Required user manual source not found: $ManualMdPath"
    }
    if (-not (Test-Path $PdfRenderer)) {
        throw "PDF manual renderer script not found: $PdfRenderer"
    }
    $ReleaseLabel = ""
    if ($ExeName -match '(?:^|[-_])(v\d+(?:\.\d+)*(?:(?:a|b|rc)\d+)?)$') {
        $ReleaseLabel = $Matches[1]
    }
    $PdfArgs = @(
        $PdfRenderer,
        "--input", $ManualMdPath,
        "--output", $ManualPdfPath,
        "--page-size", $PdfPageSize
    )
    if ($ReleaseLabel) {
        $PdfArgs += @("--release-label", $ReleaseLabel)
    }
    if ($PdfBrowser) {
        $PdfArgs += @("--browser", $PdfBrowser)
    }
    Invoke-Checked -FilePath $BuildPython -Arguments $PdfArgs -Description "Render USER_MANUAL.pdf from docs/USER_MANUAL.md"

    if (Test-Path $ZipPath) {
        Remove-Item -Force $ZipPath
    }
    Write-Host "==> Creating shareable release archive: $ZipPath" -ForegroundColor Cyan
    Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $ZipPath -Force

    # Fail-closed verification of shareable ZIP contents (LICENSE.txt, NOTICE.txt, USER_MANUAL.pdf, .exe)
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zipVerify = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        $entryMap = @{}
        foreach ($ent in $zipVerify.Entries) {
            $entryMap[$ent.FullName] = $ent
        }
        foreach ($reqEntry in $RequiredZipEntries) {
            if (-not $entryMap.ContainsKey($reqEntry)) {
                throw "Release ZIP is missing required entry '$reqEntry': $ZipPath"
            }
        }
        $hasInternalEntries = $false
        foreach ($entryName in $entryMap.Keys) {
            if ($entryName -match '^_internal[/\\]') {
                $hasInternalEntries = $true
                break
            }
        }
        if (-not $hasInternalEntries) {
            throw "Release ZIP is missing PyInstaller '_internal/' runtime directory entries: $ZipPath"
        }
        if ($entryMap.ContainsKey("USER_MANUAL.md")) {
            throw "Release ZIP should bundle USER_MANUAL.pdf instead of raw USER_MANUAL.md: $ZipPath"
        }
        $pdfEntry = $entryMap["USER_MANUAL.pdf"]
        if ($pdfEntry.Length -lt 16384) {
            throw "Bundled USER_MANUAL.pdf is unexpectedly small ($($pdfEntry.Length) bytes): $ZipPath"
        }
        $pdfStream = $pdfEntry.Open()
        try {
            $sigBytes = New-Object byte[] 5
            $readCount = $pdfStream.Read($sigBytes, 0, 5)
            $sigText = [System.Text.Encoding]::ASCII.GetString($sigBytes, 0, $readCount)
            if ($sigText -ne "%PDF-") {
                throw "Bundled USER_MANUAL.pdf failed %PDF- signature verification (got '$sigText')."
            }
        } finally {
            $pdfStream.Dispose()
        }
    } finally {
        $zipVerify.Dispose()
    }
    Write-Host "  [PASS] Verified release ZIP entries ($($RequiredZipEntries -join ', '))." -ForegroundColor Green

    # Generate SHA256SUMS.txt for the shareable ZIP archive (sole Windows distribution artifact)
    $ZipHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $ChecksumPath = Join-Path $DistDir "SHA256SUMS.txt"
    Set-Content -Path $ChecksumPath -Value "$ZipHash  $ZipName" -Encoding UTF8

    if (-not $SkipSmokeTest) {
        Write-Host "==> Running isolated clean-room smoke test on extracted ZIP (no Python on PATH)..." -ForegroundColor Cyan
        $SmokeDir = Join-Path $env:TEMP ("rc_exe_smoke_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
        $SmokeLocalAppData = Join-Path $SmokeDir "_localappdata"
        $SmokeExe = Join-Path $SmokeDir "$ExeName.exe"
        New-Item -ItemType Directory -Force -Path $SmokeDir, $SmokeLocalAppData | Out-Null

        $origPath = $env:PATH
        $origLocalAppData = $env:LOCALAPPDATA
        $origLocation = Get-Location
        try {
            [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $SmokeDir)
            $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\Wbem"
            $env:LOCALAPPDATA = $SmokeLocalAppData
            Set-Location $SmokeDir

            $smokeChecks = @(
                @("--version"),
                @("doctor"),
                @("validate-config"),
                @("demo", "--scenario", "S01", "--mode", "mock"),
                @("demo", "--scenario", "S02", "--mode", "mock"),
                @("demo", "--scenario", "S14", "--mode", "mock"),
                @("demo", "--scenario", "S24", "--mode", "mock"),
                @("run", "--workflow", "S05", "--mode", "mock"),
                @("verify", "--suite", "all")
            )

            foreach ($checkArgs in $smokeChecks) {
                $label = "$ExeName.exe " + ($checkArgs -join " ")
                Write-Host "  [SMOKE] $label"
                $prevEAP = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                try {
                    $output = & $SmokeExe @checkArgs 2>&1
                    $exitCode = $LASTEXITCODE
                } finally {
                    $ErrorActionPreference = $prevEAP
                }
                if ($exitCode -ne 0) {
                    $output | ForEach-Object { Write-Host $_ }
                    throw "Clean-room smoke test failed: $label (exit code $exitCode)"
                }
                if ($checkArgs[0] -eq "doctor") {
                    $joined = ($output | Out-String)
                    if ($joined -notmatch "Standalone Frozen Executable") {
                        throw "Expected 'Standalone Frozen Executable' in doctor output."
                    }
                    # Enterprise: the frozen exe itself must load every bundled PostgreSQL / MySQL driver (incl. libpq).
                    if ($Profile -eq "enterprise") {
                        $driverLine = ($output | Where-Object { "$_" -match "Database Drivers:" } | Select-Object -First 1)
                        if ("$driverLine" -notmatch "^\[PASS\] Database Drivers: PostgreSQL ready .* \| MySQL ready ") {
                            $output | ForEach-Object { Write-Host $_ }
                            throw "Enterprise build cannot load its bundled database drivers: '$driverLine'"
                        }
                        Write-Host "  [PASS] $driverLine" -ForegroundColor Green
                    }
                }
            }

            # Verify auto-bootstrapped workspace & Gate 6 MIT license PASS inside frozen exe
            foreach ($expectedPath in @("runtime.json", "input", "output", "output\acceptance_verification.json")) {
                if (-not (Test-Path (Join-Path $SmokeDir $expectedPath))) {
                    throw "Clean-room smoke test missing expected artifact: $expectedPath"
                }
            }
            $accJson = Get-Content (Join-Path $SmokeDir "output\acceptance_verification.json") -Raw | ConvertFrom-Json
            if ($accJson.overall_status -ne "PASSED") {
                throw "Acceptance suite overall_status was '$($accJson.overall_status)' instead of PASSED."
            }
            $gate6 = $accJson.documentary_gates | Where-Object { $_.item -eq 6 }
            if (-not $gate6 -or $gate6.status -ne "PASS") {
                throw "Gate 6 (Licensing & Asset Separation) did not PASS inside frozen executable: $($gate6 | ConvertTo-Json -Compress)"
            }
            Write-Host "  [PASS] Clean-room smoke test passed (5/5 automated checks + Gate 6 MIT license + all scenarios S01/S02/S14/S24/S05)." -ForegroundColor Green
        } finally {
            Set-Location $origLocation
            $env:PATH = $origPath
            $env:LOCALAPPDATA = $origLocalAppData
            Remove-Item -Recurse -Force $SmokeDir -ErrorAction SilentlyContinue
        }
    }

    $ZipSizeMB = [math]::Round((Get-Item $ZipPath).Length / 1MB, 2)
    Write-Host ""
    Write-Host "================================================================================" -ForegroundColor Green
    Write-Host "BUILD COMPLETE ($Profile)" -ForegroundColor Green
    Write-Host "  Bundle Folder  : $BundleDir"
    Write-Host "  Shareable ZIP  : $ZipPath ($ZipSizeMB MB)"
    Write-Host "  Checksums      : $ChecksumPath"
    Write-Host "================================================================================" -ForegroundColor Green
} finally {
    if ($createdTempVenv -and -not $KeepBuildVenv -and -not $ReuseBuildVenv) {
        Remove-Item -Recurse -Force $BuildVenvDir -ErrorAction SilentlyContinue
    }
}
