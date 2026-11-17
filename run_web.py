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
    port = settings.WEB_PORT
    # The debug reloader's child process runs this again while the parent holds the port: leave it alone.
    if os.environ.get("WERKZEUG_RUN_MAIN") != "true" and port_in_use(settings.WEB_HOST, port):
        # Another copy (an earlier F5 session, run_server.py or the service) already has the port: use the next free one
        # so F5 still works. The browser opens on the port printed in "Running on ...".
        free = next((p for p in range(port + 1, port + 11) if not port_in_use(settings.WEB_HOST, p)), None)
        if free is None:
            print(f"Ports {port}-{port + 10} are all in use. Stop the other dashboard or set WEB_PORT in .env.",
                  file=sys.stderr, flush=True)
            os._exit(1)
        print(f"Port {port} is already in use (another dashboard is running). Using port {free} instead.", flush=True)
        port = free
    from web.app import app
    app.run(host=settings.WEB_HOST, port=port, debug=settings.WEB_DEBUG)
