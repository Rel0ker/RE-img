$ErrorActionPreference = "Stop"
python -m pip install -r requirements.txt
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "REimg-1.0.0" --icon "assets\reimg.ico" --add-data "assets\reimg-app.png;assets" --add-data "assets\reimg.ico;assets" REimg.py
