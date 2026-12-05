<#
  Builds the Windows app and its installer.

    powershell -ExecutionPolicy Bypass -File windows\build.ps1
    powershell -ExecutionPolicy Bypass -File windows\build.ps1 -SkipInstaller   # app folder only

  Needs Python 3.10+ (64-bit) and, for the installer, Inno Setup 6:
    winget install JRSoftware.InnoSetup

  Output:
    dist\PEOLiveTV\PEOLiveTV.exe              the app (portable folder)
    dist\PEO-Live-TV-Setup-<version>.exe      the installer
#>
param([switch]$SkipInstaller)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Invoke-Checked {
    param([string]$Exe, [string[]]$ArgList)
    & $Exe @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$Exe failed with exit code $LASTEXITCODE" }
}

# 1. Build environment (kept in build\venv so it's reused between builds).
$Venv = Join-Path $Root 'build\venv'
$Py = Join-Path $Venv 'Scripts\python.exe'
if (-not (Test-Path $Py)) {
    Write-Host '==> Creating build environment'
    if (Get-Command py -ErrorAction SilentlyContinue) { Invoke-Checked 'py' @('-3', '-m', 'venv', $Venv) }
    else { Invoke-Checked 'python' @('-m', 'venv', $Venv) }
}
Write-Host '==> Installing build dependencies'
Invoke-Checked $Py @('-m', 'pip', 'install', '--quiet', '--disable-pip-version-check',
                     '-r', 'windows\requirements.txt')

# 2. App folder.
Write-Host '==> Building dist\PEOLiveTV'
Invoke-Checked $Py @('-m', 'PyInstaller', '--noconfirm', '--clean', '--log-level', 'WARN',
                     '--distpath', 'dist', '--workpath', 'build\pyinstaller',
                     'windows\peotv-live.spec')

if ($SkipInstaller) { Write-Host 'Done: dist\PEOLiveTV\PEOLiveTV.exe'; exit 0 }

# 3. Installer.
$Version = (Select-String -Path 'peolive_core.py' -Pattern '^__version__ = "(.+)"').Matches[0].Groups[1].Value
$Iscc = $null
$Found = Get-Command 'iscc.exe' -ErrorAction SilentlyContinue
if ($Found) { $Iscc = $Found.Source }
foreach ($Candidate in @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
                         "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
                         "$env:ProgramFiles\Inno Setup 6\ISCC.exe")) {
    if (-not $Iscc -and (Test-Path $Candidate)) { $Iscc = $Candidate }
}
if (-not $Iscc) { throw 'Inno Setup 6 not found. Install it with: winget install JRSoftware.InnoSetup' }

Write-Host "==> Building installer (version $Version)"
Invoke-Checked $Iscc @('/Qp', "/DAppVersion=$Version", 'windows\installer.iss')
Write-Host "Done: dist\PEO-Live-TV-Setup-$Version.exe"
