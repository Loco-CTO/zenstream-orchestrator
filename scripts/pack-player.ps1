$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$release = Join-Path $root 'launcher/release'
$player = Join-Path $root 'dist/backend/player'
$version = (Get-Content -LiteralPath (Join-Path $player 'player.json') -Raw | ConvertFrom-Json).version
if ($version -notmatch '^\d+\.\d+\.\d+(-rc\.\d+)?$') { throw "Invalid Web version" }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = Join-Path $release "ZenStream-Web-$version-win-x64.zip"
if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip }
[IO.Compression.ZipFile]::CreateFromDirectory($player,$zip)
Copy-Item -LiteralPath (Join-Path $root 'compose.server.yaml') -Destination $release -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'update-player.ps1') -Destination $release -Force
$files = @(Get-ChildItem -LiteralPath $release -File -Filter '*.exe') + @(
    Get-Item -LiteralPath $zip
    Get-Item -LiteralPath (Join-Path $release 'compose.server.yaml')
    Get-Item -LiteralPath (Join-Path $release 'update-player.ps1')
)
$checksums = $files | ForEach-Object {
    $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $($_.Name)"
}
[IO.File]::WriteAllLines((Join-Path $release 'SHA256SUMS.txt'),[string[]]$checksums,[Text.Encoding]::ASCII)
