$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$release = Join-Path $root 'launcher/release'
Copy-Item -LiteralPath (Join-Path $root 'compose.server.yaml') -Destination $release -Force
$files = @(Get-ChildItem -LiteralPath $release -File -Filter '*.exe' | Sort-Object Name) + @(
    Get-Item -LiteralPath (Join-Path $release 'compose.server.yaml')
)
$checksums = $files | ForEach-Object {
    $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $($_.Name)"
}
[IO.File]::WriteAllLines((Join-Path $release 'SHA256SUMS.txt'),[string[]]$checksums,[Text.Encoding]::ASCII)
