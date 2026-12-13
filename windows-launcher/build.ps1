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
    app.py

Write-Host "Build completed: $PSScriptRoot\dist\LFSRankHostLauncher.exe"
