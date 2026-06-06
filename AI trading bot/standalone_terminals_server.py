from __future__ import annotations

import http.server
import os
import socketserver

PORT = 8090


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return


def main() -> None:
    directory = os.path.dirname(os.path.abspath(__file__))
    os.chdir(directory)
    with ReusableTCPServer(("", PORT), QuietHandler) as httpd:
        print("Standalone terminals tilgjengelig på:")
        print(f"  http://localhost:{PORT}/crypto_terminal_live.html")
        print(f"  http://localhost:{PORT}/economy_terminal_live.html")
        print("Denne serveren er separat og berorer ikke dashboard_server.py eller supervisor.py.")
        httpd.serve_forever()


if __name__ == "__main__":
    main()