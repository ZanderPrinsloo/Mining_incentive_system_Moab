import os
import socket
import sys

from config import settings


def port_in_use(host, port):
    """True if something already answers on host:port (Windows lets two servers share a port)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, port)) == 0


if __name__ == "__main__":
    # The debug reloader's child process runs this again while the parent holds the port.
    if os.environ.get("WERKZEUG_RUN_MAIN") != "true" and port_in_use(settings.WEB_HOST, settings.WEB_PORT):
        sys.exit(f"Port {settings.WEB_PORT} is already in use - the dashboard is probably already running "
                 f"(another terminal or VS Code debug session). Stop it first (Shift+F5), or set WEB_PORT in .env.")
    from web.app import app
    app.run(host=settings.WEB_HOST, port=settings.WEB_PORT, debug=settings.WEB_DEBUG)
