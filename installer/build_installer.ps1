$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Py = Join-Path $Root "venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "python"
}

Write-Host "Building AtlasSetupWizard.exe with PyInstaller..."
& $Py -m pip install --quiet pyinstaller
& $Py -m PyInstaller --noconfirm --onefile --windowed --name "AtlasSetupWizard" --add-data "assets\fonts;assets\fonts" --distpath "installer\dist" "installer\setup_wizard.py"

$Iscc = Get-Command iscc -ErrorAction SilentlyContinue
if ($Iscc) {
    Write-Host "Compiling Inno Setup installer..."
    & iscc "installer\atlas_installer.iss"
    Write-Host "Done! Output in installer\dist\Atlas-AI-PC-Control-Setup.exe"
} else {
    Write-Host "PyInstaller build complete: installer\dist\AtlasSetupWizard.exe"
    Write-Host "Install Inno Setup 6 (iscc) and run 'iscc installer\atlas_installer.iss' to package the full Setup.exe."
}
