# Windows 打包脚本：生成带自定义图标的独立单文件软件 dist\NetLoadStudio.exe
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WorkDir = "D:\AntigravityStorage\Temp\pyinstaller-netload"

New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null

python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --onefile `
    --name "NetLoadStudio" `
    --exclude-module numpy `
    --exclude-module scipy `
    --exclude-module matplotlib `
    --exclude-module pytest `
    --icon "$ProjectDir\assets\app_icon.ico" `
    --add-data "$ProjectDir\assets\app_icon.ico;assets" `
    --add-data "$ProjectDir\assets\app_icon.png;assets" `
    --add-data "$ProjectDir\assets\app_icon_48.png;assets" `
    --distpath "$ProjectDir\dist" `
    --workpath "$WorkDir\build" `
    --specpath "$WorkDir\spec" `
    "$ProjectDir\app_gui.py"

Write-Host "`n[完成] 独立软件已生成: $ProjectDir\dist\NetLoadStudio.exe" -ForegroundColor Green
