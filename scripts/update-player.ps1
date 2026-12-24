# Run locally as the launcher user, after stopping the server.
[CmdletBinding(DefaultParameterSetName='Install')]
param(
    [Parameter(Mandatory, ParameterSetName='Install')][string]$Archive,
    [Parameter(Mandatory, ParameterSetName='Install')][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$Sha256,
    [Parameter(Mandatory, ParameterSetName='Rollback')][switch]$Rollback,
    [Parameter(Mandatory)][string]$Profile,
    [string]$ServerVersion = '1.13.0'
)
$ErrorActionPreference = 'Stop'
$root = Join-Path (Resolve-Path -LiteralPath $Profile).Path 'players'
$active = Join-Path $root 'active-player'
if ($Rollback) {
    if (Test-Path -LiteralPath $active) { Remove-Item -LiteralPath $active }
    return
}
$stableVersion = '^1\.13\.\d+$'
$previewVersion = '^1\.13\.\d+-rc\.[1-9]\d*$'
$previewServer = $ServerVersion -cmatch $previewVersion
if (!$previewServer -and $ServerVersion -cnotmatch $stableVersion) { throw 'This installer supports the ZenStream 1.13 line only.' }
$archivePath = (Resolve-Path -LiteralPath $Archive).Path
$expected = $Sha256.ToLowerInvariant()
Add-Type -AssemblyName System.IO.Compression.FileSystem
New-Item -ItemType Directory -Path $root -Force | Out-Null
$pending = Join-Path $root ([guid]::NewGuid().ToString())
$target = Join-Path $root $expected
# Hold a read lock across verification and extraction.
$lock = [IO.File]::OpenRead($archivePath)
try {
    if ((Get-FileHash -InputStream $lock -Algorithm SHA256).Hash -ne $expected) { throw 'Web archive checksum mismatch' }
    if (Test-Path -LiteralPath $target) { throw 'Already staged. Use a fresh verified archive or restore the bundled player.' }
    [IO.Compression.ZipFile]::ExtractToDirectory($archivePath,$pending)
    $version = (Get-Content -Raw -LiteralPath (Join-Path $pending 'player.json') | ConvertFrom-Json).version
    if (($previewServer -and $version -cne $ServerVersion) -or
        (!$previewServer -and $version -cnotmatch $stableVersion)) { throw 'Incompatible player' }
    foreach ($file in @('server.js','.next/BUILD_ID','public/sw.js','node_modules/next/package.json')) {
        if (!(Test-Path -LiteralPath (Join-Path $pending $file) -PathType Leaf)) { throw "Missing $file" }
    }
    [IO.Directory]::Move($pending,$target)
    $pointer = Join-Path $root ([guid]::NewGuid().ToString())
    [IO.File]::WriteAllText($pointer,$expected,[Text.Encoding]::ASCII)
    if (Test-Path -LiteralPath $active) {
        [IO.File]::Replace($pointer,$active,(Join-Path $root ('previous-'+[guid]::NewGuid())))
    } else { [IO.File]::Move($pointer,$active) }
} finally { $lock.Dispose() }
Write-Output "Selected Web $version. Restart the launcher and verify /zenstream-web.json."
