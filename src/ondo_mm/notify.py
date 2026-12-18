import json
import logging
import os
import socket
import ssl
import threading
from http.client import HTTPSConnection
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)
# Local DNS for api.telegram.org is poisoned on this network. Connect to the
# address returned by 1.1.1.1 and keep the real hostname for TLS.
TELEGRAM_API_IP = "149.154.166.110"


def load_dotenv(path: Path):
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class TelegramNotify:
    def __init__(self, token="", chat_id="", minutes=60, opener=None):
        self.token = (token or "").strip()
        self.chat_id = (chat_id or "").strip()
        self.enabled = bool(self.token and self.chat_id)
        try:
            minutes = float(minutes)
        except (TypeError, ValueError):
            minutes = 60
        self.interval = (minutes if minutes > 0 else 60) * 60
        self._opener = opener or urlopen

    @classmethod
    def from_env(cls, roots=None):
        if roots is None:
            roots = (Path.cwd(), Path(__file__).resolve().parents[2])
        for root in roots:
            load_dotenv(Path(root) / ".env")
        return cls(
            os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            os.environ.get("TELEGRAM_CHAT_ID", ""),
            os.environ.get("TELEGRAM_HEARTBEAT_MINUTES", "60"),
        )

    def send(self, text, wait=False):
        if not self.enabled:
            return
        worker = threading.Thread(target=self._post, args=(text,), daemon=True)
        worker.start()
        if wait:
            worker.join(timeout=20)

    def send_photo(self, image, wait=False, caption=""):
        if not self.enabled:
            return False
        result = {}

        def run():
            result["ok"] = self._post_photo(image, caption)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        if wait:
            worker.join(timeout=20)
            return result.get("ok", False)
        return True

    def _post(self, text):
        # Log only the error type. urllib includes the bot token in the URL.
        body = json.dumps({
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }).encode()
        if self._opener is not urlopen:
            request = Request(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data=body,
                headers={"Content-Type": "application/json"},
            )
            try:
                with self._opener(request, timeout=8) as response:
                    response.read()
            except (OSError, URLError, TimeoutError, ValueError):
                log.warning("telegram notify failed")
            return
        self._post_direct(body)

    def _post_direct(self, body):
        conn = HTTPSConnection("api.telegram.org", 443, timeout=15)
        try:
            raw = socket.create_connection((TELEGRAM_API_IP, 443), 15)
            conn.sock = ssl.create_default_context().wrap_socket(
                raw, server_hostname="api.telegram.org")
            conn.request(
                "POST",
                f"/bot{self.token}/sendMessage",
                body=body,
                headers={"Host": "api.telegram.org", "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            response.read()
            if response.status != 200:
                log.warning("telegram notify failed")
        except (OSError, TimeoutError, ValueError):
            log.warning("telegram notify failed")
        finally:
            conn.close()

    def _post_photo(self, image, caption=""):
        boundary = "ondo-mm-photo"
        chunks = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{self.chat_id}\r\n".encode(),
        ]
        if caption:
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n".encode()
            )
        chunks.extend([
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"cross-day.png\"\r\n"
             "Content-Type: image/png\r\n\r\n").encode(),
            image,
            f"\r\n--{boundary}--\r\n".encode(),
        ])
        body = b"".join(chunks)
        conn = HTTPSConnection("api.telegram.org", 443, timeout=20)
        try:
            raw = socket.create_connection((TELEGRAM_API_IP, 443), 20)
            conn.sock = ssl.create_default_context().wrap_socket(
                raw, server_hostname="api.telegram.org")
            conn.request(
                "POST",
                f"/bot{self.token}/sendPhoto",
                body=body,
                headers={
                    "Host": "api.telegram.org",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Content-Length": str(len(body)),
                },
            )
            response = conn.getresponse()
            response.read()
            if response.status != 200:
                log.warning("telegram photo status %s", response.status)
                return False
            return True
        except (OSError, TimeoutError, ValueError):
            log.warning("telegram notify failed")
            return False
        finally:
            conn.close()
