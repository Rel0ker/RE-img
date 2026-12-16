$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
cargo build --release
if ($LASTEXITCODE -ne 0) {
    throw "Сборка RE:img завершилась с ошибкой."
}
$version = (cargo metadata --offline --no-deps --format-version 1 | ConvertFrom-Json).packages[0].version
$destination = Join-Path $PSScriptRoot "REimg-$version.exe"
Copy-Item -LiteralPath .\target\release\reimg.exe -Destination $destination -Force
Write-Host "Готово: $destination"
