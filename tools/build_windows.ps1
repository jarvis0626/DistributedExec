param([string]$Python = 'python')
$ErrorActionPreference = 'Stop'
# On GitHub, name the failed step on the run's summary page as well as in its log.
function Write-BuildError([string[]]$Lines) {
    if ($env:GITHUB_ACTIONS) { Write-Host ('::error::' + (($Lines -join "`n") -replace '%', '%25' -replace "`r", '' -replace "`n", '%0A')) }
}
trap { Write-BuildError "$_"; break }
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $projectRoot
$buildPython = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $buildPython)) {
    & $Python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Creating the Python 3.12 build environment failed' }
}
& $buildPython -m pip install -r requirements-lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Installing pinned build dependencies failed' }
& $buildPython tools/collect_licenses.py
if ($LASTEXITCODE -ne 0) { throw 'License collection failed' }
& $buildPython -m pytest -m 'not docker and not browser' -q --tb=short | Tee-Object -Variable testOutput
if ($LASTEXITCODE -ne 0) {
    Write-BuildError ($testOutput | Select-Object -Last 45)
    throw 'Acceptance tests failed'
}
& $buildPython -m PyInstaller --noconfirm DistributedExec.spec
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed' }
$builtExecutable = Join-Path $projectRoot 'dist\DistributedExec\DistributedExec.exe'
$smokeProcess = Start-Process -FilePath $builtExecutable -ArgumentList 'smoke' -WindowStyle Hidden -Wait -PassThru
if ($smokeProcess.ExitCode -ne 0) {
    Write-BuildError (Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA 'DistributedExec') -Recurse -Filter '*.log' -ErrorAction SilentlyContinue | Get-Content -Tail 20)
    throw 'Packaged application smoke test failed; see per-user logs'
}
Write-Output "Built and smoke-tested: $builtExecutable"
& (Join-Path $PSScriptRoot 'build_installer.ps1') -Python $buildPython
& $buildPython tools/installer_smoke.py
if ($LASTEXITCODE -ne 0) { throw 'Installer install/uninstall smoke test failed' }
