# Deploying the Moab Dashboard to a company server

The app is a Flask dashboard served by **Waitress** that reads the bonus database **STPTM15000** on SQL Server.
This guide installs it as a **Windows service** that starts automatically on boot and is reachable on the intranet
at `http://<server>:5004` (Doornkop 5000, Tshepong 5001, Pakisa 5002, Mponeng 5003, Moab 5004).

---

## Before you start

You need on the server:

1. **Python 3.12+, installed "for all users"** (e.g. `C:\Program Files\Python312`). The service runs the real
   `python.exe` behind the `.venv`, so the service account must be able to read that Python folder — a per-user install
   under someone's `AppData` usually fails for a service account.
2. **ODBC Driver 17 for SQL Server** (the driver named in `config\config.yaml`). Check with:
   ```bat
   reg query "HKLM\SOFTWARE\ODBC\ODBCINST.INI\ODBC Driver 17 for SQL Server"
   ```
   If missing, install it from
   https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server (ask IT if needed).
3. **Network access** from the server to the SQL Server that holds STPTM15000.
4. The **`.env` file** (not in git). Create it in the project folder on the server:
   ```
   DB_SERVER=<sql-server>\<instance>
   DB_DATABASE=STPTM15000
   ```
   (Copy `.env.example`. Other variables, the same as Pakisa / Tshepong: `DB_DRIVER`, `DB_USERNAME`, `DB_PASSWORD`,
   `DB_TRUSTED` (1 = Windows login, 0 = SQL login), `DB_TRUST_CERT` (TrustServerCertificate, on by default), `WEB_PORT`.)
   By default Moab uses **Windows authentication**: the account the service runs as must have read access to STPTM15000.
   No stored procedures or extra database objects are needed — the dashboard only reads.

---

## Deployment steps

Copy the whole project folder to the server (e.g. `C:\inetpub\moab`). Then, on the server:

### 1. One-time setup (elevated Command Prompt)

```bat
cd C:\<path-to-project>
deploy\setup.bat
```

Creates the virtual environment, installs `requirements.txt` (incl. Waitress) + `pywin32`, and opens firewall
port 5004. Needs internet for pip.

### 2. Install and start the service

```bat
deploy\install_service.bat DOMAIN\serviceaccount password
```

Because the app uses Windows authentication, run the service as an account that can read STPTM15000 (LocalSystem
usually cannot). Without arguments it installs as LocalSystem.

### 3. Verify

On the server: `http://localhost:5004`. From another PC: `http://<server-name>:5004`.

To uninstall: `deploy\uninstall_service.bat`.

---

## Day-to-day operations

| Task | Command |
|---|---|
| Start service | `deploy\start_service.bat` (or `.venv\Scripts\python.exe run_service.py start`) |
| Stop service | `deploy\stop_service.bat` (or `.venv\Scripts\python.exe run_service.py stop`) |
| Restart service | `.venv\Scripts\python.exe run_service.py restart` |
| Run in the foreground (test) | `.venv\Scripts\python.exe run_server.py` (Ctrl+C to stop) |
| On your own PC | press **F5** in VS Code (Flask; uses the next free port if 5004 is taken) |

The service is **`iCalcMoabDashboard`** — shown as **"iCalc Moab Khotsong Stoping Bonus Dashboard"** in services.msc
(search for "iCalc"). Every .bat file and every `run_service.py` command checks for administrator rights first. Logs: `logs\service.log` (service) and `logs\moab.log` (dashboard).

The first start after an update can take a minute while each month's data is cached (`data\cache`); after that
screens load in under a second. **Reload data** in the dashboard clears the cache.

---

## Updating to a new version

```bat
cd C:\<path-to-project>
git pull
deploy\setup.bat
.venv\Scripts\python.exe run_service.py restart
```

---

## Troubleshooting

- **Works on the server but not from other PCs** — firewall: re-run `deploy\setup.bat` elevated, or ask IT to
  open TCP 5004.
- **Pages load but show "Could not load data"** — the service account cannot reach or read STPTM15000, or the ODBC
  driver differs from `config\config.yaml`.
- **Service won't start / error 1053** — read `logs\service.log` first, then Event Viewer → Application log (source
  `iCalcMoabDashboard`). The service reports "running" immediately and loads the dashboard afterwards, so 1053 now
  points to Python itself not starting: check the Python install is "for all users" and that `deploy\setup.bat` ran
  (it installs pywin32). Reinstall after moving the folder: `uninstall_service.bat` then `install_service.bat`.
- **Port already used** — set `PORT=<other>` as a system environment variable for the service (and open that port).
