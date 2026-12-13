$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m PyInstaller `
    --noconfirm `
    --onefile `
    --windowed `
    --name LFSRankHostLauncher `
    --icon="assets\app.ico" `
    --add-data "ui.html;." `
    --add-data "assets;assets" `
    --add-data "..\bot-client\system.py;bot" `
    --add-data "..\bot-client\mods.json;bot" `
    --hidden-import cachetools `
    --hidden-import cryptography.hazmat.primitives.asymmetric.ed25519 `
    --hidden-import cryptography.hazmat.primitives.serialization `
    app.py

Write-Host "Build completed: $PSScriptRoot\dist\LFSRankHostLauncher.exe"
