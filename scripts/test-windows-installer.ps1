$ErrorActionPreference = "Stop"

if (!$IsWindows -or $env:GITHUB_ACTIONS -ne "true" -or $env:RUNNER_ENVIRONMENT -ne "github-hosted") {
    throw "Run installer verification on a disposable GitHub-hosted Windows runner."
}

$projectRoot = Split-Path $PSScriptRoot -Parent
$package = Get-Content -LiteralPath (Join-Path $projectRoot "launcher/package.json") -Raw | ConvertFrom-Json
$installer = Get-Item -LiteralPath (Join-Path $projectRoot "launcher/release/ZenStream-Orchestrator-Setup-$($package.version)-x64.exe")
$destination = Join-Path $env:RUNNER_TEMP ("launcher-install-" + [Guid]::NewGuid().ToString("N"))

# NSIS consumes the final /D argument as the unquoted destination path.
$process = Start-Process -FilePath $installer.FullName -ArgumentList "/S /currentuser /D=$destination" -PassThru -Wait -WindowStyle Hidden
if ($process.ExitCode -ne 0) {
    throw "Launcher installer exited with $($process.ExitCode)."
}

$applications = @(Get-ChildItem -LiteralPath $destination -Recurse -File -Filter "ZenStream Orchestrator.exe")
if ($applications.Count -ne 1) {
    throw "Expected one installed Launcher executable under the requested install root."
}
$resources = Join-Path $applications[0].DirectoryName "resources"
& node (Join-Path $PSScriptRoot "validate-electron-package.mjs") (Join-Path $resources "app.asar")
if ($LASTEXITCODE -ne 0) {
    throw "The installed Launcher archive failed validation."
}
& node (Join-Path $PSScriptRoot "smoke-windows-backend.mjs") (Join-Path $resources "backend")
if ($LASTEXITCODE -ne 0) {
    throw "The backend from the installed Launcher failed its lifecycle smoke test."
}
