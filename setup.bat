@echo off
REM Quick setup script for Pocket Desk Agent (Windows)

echo ==================================
echo Pocket Desk Agent Setup
echo ==================================
echo.

REM Check Python
echo Checking Python version...
python --version >nul 2>&1
if errorlevel 1 (
    echo X Python not found. Please install Python 3.11+
    exit /b 1
)
python --version
echo.

REM Install package in editable mode (pdagent CLI becomes available)
echo Installing pocket-desk-agent...
pip install -e .
if errorlevel 1 (
    echo X Failed to install package
    exit /b 1
)
echo OK Package installed (pdagent CLI available)
echo.

REM Check / install Tesseract OCR
echo Checking Tesseract OCR...
tesseract --version >nul 2>&1
if errorlevel 1 (
    echo Tesseract not found. Attempting install via winget...
    winget install UB-Mannheim.TesseractOCR --silent --accept-package-agreements --accept-source-agreements >nul 2>&1
    if errorlevel 1 (
        echo ! winget install failed. Install Tesseract manually:
        echo   https://github.com/UB-Mannheim/tesseract/wiki
    ) else (
        echo OK Tesseract installed successfully
    )
) else (
    echo OK Tesseract already installed
)
echo.
REM Optional: agent-desktop (needs Node.js) lets the bot press app buttons via Windows accessibility
echo Checking agent-desktop (optional)...
where agent-desktop >nul 2>&1
if errorlevel 1 (
    where npm >nul 2>&1
    if errorlevel 1 (
        echo ! Node.js not found: skipping agent-desktop. Everything still works with screen reading.
        echo   To add it later: install Node.js from https://nodejs.org, then run: pdagent setup
    ) else (
        echo Installing agent-desktop...
        call npm install -g agent-desktop@1.4.1
        if errorlevel 1 (
            echo ! agent-desktop install failed. The bot falls back to screen reading.
        ) else (
            echo OK agent-desktop installed
        )
    )
) else (
    echo OK agent-desktop already installed
)
echo.

REM Check authentication
if exist "%USERPROFILE%\.config\antigravity-chatbot\tokens.json" (
    echo OK Already authenticated
) else (
    if exist "%USERPROFILE%\.config\pdagent-gemini\tokens.json" (
        echo OK Already authenticated
    ) else (
        if exist "%USERPROFILE%\.gemini\oauth_creds.json" (
            echo OK Already authenticated
        ) else (
            echo ! Authentication required
            echo.
            echo Run: pdagent auth
            echo Choose an OAuth mode to authenticate with Gemini
        )
    )
)

echo.
echo ==================================
echo Setup Complete!
echo ==================================
echo.
echo Next steps:
echo 1. Run: pdagent configure (bot token, your Telegram ID, AI sign-in^)
echo 2. Run: pdagent auth (if not authenticated^)
echo 3. Run: pdagent
echo.
echo For detailed instructions, see README.md
pause
