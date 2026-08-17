@echo off
cd /d "%~dp0"

if not exist .venv (
  echo Creating virtual environment...
  python -m venv .venv
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt

if not exist .env (
  copy .env.example .env >nul
  echo.
  echo Created .env — open it and paste TELEGRAM_BOT_TOKEN from @BotFather
  echo Then run this file again.
  notepad .env
  pause
  exit /b 1
)

python bot.py
pause
