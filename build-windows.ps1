$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    python -m PyInstaller --noconfirm --distpath dist --workpath build AICMaster.spec
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed' }
    Copy-Item -LiteralPath 'README.md' -Destination 'dist/AICMaster/README.md'
    Compress-Archive -Path 'dist/AICMaster' -DestinationPath 'dist/AICMaster-Windows-x64.zip' -Force
} finally {
    Pop-Location
}
