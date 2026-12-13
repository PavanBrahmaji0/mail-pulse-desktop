# MailPulse Desktop

A private, local-first desktop application that connects to multiple email
accounts (IMAP and Gmail OAuth2), reads emails and `.pdf` attachments (with
automatic decryption and **LiteParse + `ocria-nano`** CPU OCR), filters out
spam/promotional clutter, and summarizes **Financial Changes**, **Deliveries &
Tracking**, **Important & Actionable Emails**, and **PDF Attachment Summaries**
in a clean interactive desktop window.

## Tech Stack

- **Backend**: Python 3.13, FastAPI, Uvicorn
- **Desktop Window**: Dedicated Edge App Mode window (`desktop_app.py`) + silent `wscript` launcher (`launch_desktop.vbs`) + custom `.ico` (`icon_gen.py`)
- **Database & Cache**: Local SQLite (`data/mailpulse.db`, WAL mode)
- **Email Fetching**: Multi-account IMAP SSL + Gmail API (OAuth2)
- **PDF Decryption & OCR**: `pypdf` + `LiteParse` + `ocria-nano`
- **AI Analysis**: Local Ollama (`openai` compatible endpoint) with deterministic offline heuristic fallback

## Setup

```powershell
git clone https://github.com/PavanBrahmaji0/mail-pulse-desktop.git
cd mail-pulse-desktop
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\lit models pull ocria-nano
copy .env.example .env
```

## Create Windows Desktop Shortcut

Run the automated PowerShell script to generate `assets/app_icon.ico` and place
**MailPulse Desktop.lnk** on your Windows Desktop:

```powershell
powershell -ExecutionPolicy Bypass -File ".\create_shortcut.ps1"
```

You can also click **Create Windows Desktop Shortcut** inside **Settings & Accounts** in the app.

## Launch

- Double-click **MailPulse Desktop** on your Windows Desktop, or
- Double-click `launch_desktop.vbs` / `launch_desktop.bat`, or
- Run `.venv\Scripts\python.exe desktop_app.py`.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest tests
```

## License

MIT — see [LICENSE](./LICENSE).
