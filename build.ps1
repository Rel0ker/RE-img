$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) {
    throw "Не удалось установить зависимости. Проверьте выбранный Python и повторите сборку."
}

python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name "REimg-1.0.1" `
    --icon "assets\reimg.ico" `
    --add-data "assets\reimg-app.png;assets" `
    --add-data "assets\reimg.ico;assets" `
    --hidden-import "pystray._win32" `
    REimg.py
if ($LASTEXITCODE -ne 0) {
    throw "Сборка PyInstaller завершилась с ошибкой."
}
