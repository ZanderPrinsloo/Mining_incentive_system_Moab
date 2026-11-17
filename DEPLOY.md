# Deploying the Moab Khotsong Dashboard to a company server

The app is a Flask dashboard (Waitress WSGI server) that reads the iCalc bonus database **STPTM15000** on SQL Server.
This guide installs it as a **Windows service** that starts automatically on boot and is reachable on the intranet at
`http://<server>:5004` (Doornkop 5000, Tshepong 5001, Pakisa 5002, Mponeng 5003, Moab 5004).

The dashboard only reads: no stored procedures or extra database objects are needed.

---

## Before you start

You need on the server:

1. **Python 3.12+**.
2. **ODBC Driver 17 for SQL Server**. Check with:
   ```bat
   reg query "HKLM\SOFTWARE\ODBC\ODBCINST.INI\ODBC Driver 17 for SQL Server"
   ```
   If missing, install it from
   https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server (ask IT if needed).
3. **Network access** from the server to the SQL Server that holds STPTM15000.
4. The **`.env` file** (not in git). Copy `.env.example` to `.env` in the project folder and set:
   ```
   DB_SERVER=<sql-server>\<instance>
   DB_DATABASE=STPTM15000
   ```
   By default the app uses **Windows authentication**: the account the service runs as must have read access to
   STPTM15000. For a SQL login instead, also set `DB_USERNAME` and `DB_PASSWORD` (setting `DB_USERNAME` switches to
   SQL login; `DB_TRUSTED=1` / `DB_TRUSTED=0` forces Windows / SQL login). `TrustServerCertificate=yes` is on by
   default (`DB_TRUST_CERT=0` turns it off).

All variables: `DB_SERVER`, `DB_DATABASE`, `DB_DRIVER`, `DB_USERNAME`, `DB_PASSWORD`, `DB_TRUSTED`, `DB_TRUST_CERT`,
`WEB_PORT`, `WEB_DEBUG`. Real environment variables always win over `.env`, and `.env` over `config\config.yaml`.

---

## Deployment steps

Copy the whole project folder to the server (not the `.venv` folder: it is rebuilt there). Then on the server:

### 1. One-time setup (elevated Command Prompt)

```bat
cd C:\<path-to-project>
deploy\setup.bat
```

Creates the virtual environment, installs the dependencies (`requirements.txt`, including `pywin32`) and opens
firewall port 5004. Needs internet for pip.

### 2. Install and start the service

```bat
deploy\install_service.bat
```

By default the service runs as **LocalSystem**. With Windows authentication that account usually has no access to
the database, so run it as an account that does:

```bat
deploy\install_service.bat DOMAIN\youruser yourpassword
```

(or use a SQL login in `.env`).

### 3. Verify

On the server open `http://localhost:5004` and `http://localhost:5004/api/health` (it reports the database
connection). From another PC open `http://<server-name>:5004`.

The first load after a fresh install reads every month from the database (about a minute); the result is cached in
`data\cache`, so later loads are instant.

Logs: `logs\moab.log` (rotating). Uninstall: `deploy\uninstall_service.bat`. Foreground test: `deploy\start.bat`.

---

## Notes

- Keep `debug: false` (the default in `config.yaml`) on a server: Flask's debug mode allows remote code execution.
- Two dashboards cannot share a port: change `WEB_PORT` in `.env` and the firewall rule if 5004 is taken.
- Unknown URLs return a normal 404 (logged as a warning); real errors return a JSON error with status 500 and the
  traceback in `logs\moab.log`.
