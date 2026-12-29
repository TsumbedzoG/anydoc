"""Local web page for converting documents to Markdown.

    pip install firecrawl-anydoc
    python webui/server.py [--port 8765] [--no-browser]

Listens on 127.0.0.1 only. Documents are converted in memory: nothing is
written to disk or sent to another machine. Stops by itself shortly after the
last tab showing the page is closed.
"""

import argparse
import base64
import hashlib
import json
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import anydoc
except ImportError:
    sys.exit("anydoc is not installed. Run: python -m pip install firecrawl-anydoc")

PAGE = Path(__file__).with_name("index.html")
MAX_BYTES = 200 * 1024 * 1024
# Long enough for a reload, or for a tab to reconnect after the computer sleeps.
GRACE_SECONDS = 5


def describe(error: BaseException) -> str:
    if isinstance(error, anydoc.NeedsOcrError):
        return (
            f"This PDF has scanned pages ({len(error.pages)} of {error.page_count}) "
            "with no text to read. It needs OCR, which this page does not do."
        )
    if isinstance(error, anydoc.EncryptedError):
        return "This file is password-protected. Remove the password and try again."
    if isinstance(error, anydoc.UnsupportedError):
        return "This file type is not supported."
    if isinstance(error, anydoc.ConvertError):
        return f"This file could not be converted: {error}"
    return "The converter failed unexpectedly on this file."


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse lets two servers share a port silently.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.tabs = 0
        self.tabs_lock = threading.Lock()
        self.tab_seen = threading.Event()

    def stop_after_last_tab(self) -> None:
        self.tab_seen.wait()  # with --no-browser, the first tab may come much later
        idle = 0
        # Counts ticks, not clock time, so time spent asleep does not add up.
        while idle < GRACE_SECONDS:
            time.sleep(1)
            idle = 0 if self.tabs else idle + 1
        print("The last tab was closed, so anydoc has stopped.", flush=True)
        self.shutdown()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if not self.is_local():
            return
        path = urlsplit(self.path).path
        if path == "/tab":
            self.hold_tab()
            return
        if path != "/":
            self.reply(404, {"error": "Not found"})
            return
        self.send(200, "text/html; charset=utf-8", PAGE.read_bytes())

    def do_POST(self) -> None:
        if not self.is_local():
            return
        url = urlsplit(self.path)
        if url.path != "/convert":
            self.reply(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BYTES:
            self.close_connection = True
            self.reply(413, {"error": "Files can be at most 200 MB."})
            return
        data = self.rfile.read(length)
        name = parse_qs(url.query).get("name", [""])[0]

        started = time.perf_counter()
        try:
            # Content first, extension second: CSV has no signature.
            source = anydoc.format_from_bytes(data) or anydoc.format_from_path(name)
            markdown = anydoc.to_markdown_bytes(data, source)
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:  # a Rust panic is not an Exception
            self.reply(422, {"error": describe(error)})
            return
        elapsed = (time.perf_counter() - started) * 1000
        self.reply(200, {"markdown": markdown, "format": source, "ms": round(elapsed, 1)})

    def hold_tab(self) -> None:
        """Keep a WebSocket open for as long as the tab is. No messages are
        exchanged: the connection ending is the signal. (A plain HTTP stream
        would use up the browser's limit of six connections per server.)"""
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or self.headers.get("Origin") != f"http://{self.headers['Host']}":
            self.reply(403, {"error": "Forbidden"})
            return
        digest = hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest()
        with self.server.tabs_lock:
            self.server.tabs += 1
        self.server.tab_seen.set()
        try:
            self.protocol_version = "HTTP/1.1"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(digest).decode())
            self.end_headers()
            self.rfile.read(1)  # returns on the browser's close frame or a dropped connection
        except OSError:
            pass
        finally:
            self.close_connection = True
            with self.server.tabs_lock:
                self.server.tabs -= 1

    def is_local(self) -> bool:
        """Reject other host names, so a website cannot reach this server by
        pointing its own domain at 127.0.0.1."""
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self.close_connection = True
        self.reply(403, {"error": "Forbidden"})
        return False

    def reply(self, status: int, body: dict) -> None:
        self.send(status, "application/json", json.dumps(body).encode())

    def send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert documents to Markdown in a local web page.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open the page")
    args = parser.parse_args()

    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError:
        server = Server(("127.0.0.1", 0), Handler)  # port taken: use any free one
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"anydoc is running at {url}\nIt stops when you close its last browser tab, or press Ctrl+C here.", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    threading.Thread(target=server.stop_after_last_tab, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
