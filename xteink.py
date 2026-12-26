"""Send an EPUB to the Xteink e-reader over the home Wi-Fi.

The reader runs a small web server while its Wi-Fi transfer screen is open. The address it shows
on that screen is saved in data/xteink.json from the /xteink page of the newspaper.
"""
import ipaddress, json, re, socket, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

SETTINGS = Path(__file__).resolve().parent / "data" / "xteink.json"


class SendError(Exception):
    pass


def address():
    try:
        return json.loads(SETTINGS.read_text()).get("address", "")
    except (OSError, ValueError):
        return ""


def clean_address(text):
    """'192.168.29.50', 'http://192.168.29.50/' or 'crosspoint.local' -> 'http://192.168.29.50'.
    Only addresses on the home network are accepted, so this can't be used to post files elsewhere."""
    text = (text or "").strip()
    if not text:
        return ""
    if not re.match(r"https?://", text, re.I):
        text = "http://" + text
    parts = urllib.parse.urlsplit(text)
    host = parts.hostname or ""
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(host))
    except (OSError, ValueError):
        raise SendError(f"Couldn't find {host or 'that address'} on the network. Check the address on the reader's screen.")
    if not ip.is_private or ip.is_loopback:
        raise SendError("That isn't an address on your home network. Use the one the reader shows on its Wi-Fi transfer screen.")
    port = f":{parts.port}" if parts.port else ""
    return f"http://{host}{port}"


def save_address(text):
    value = clean_address(text)
    SETTINGS.parent.mkdir(exist_ok=True)
    SETTINGS.write_text(json.dumps({"address": value}))
    return value


def multipart(field, filename, data, kind):
    boundary = uuid.uuid4().hex
    safe = filename.replace('"', "")
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{safe}"\r\n'
            f"Content-Type: {kind}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def send(filename, data):
    base = address()
    if not base:
        raise SendError("The newspaper doesn't know your Xteink's address yet.")
    body, kind = multipart("file", filename, data, "application/epub+zip")
    req = urllib.request.Request(base + "/upload?path=%2F", data=body, method="POST",
                                 headers={"Content-Type": kind, "Content-Length": str(len(body))})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as ex:
        said = ex.read(500).decode("utf-8", "replace").strip()
        if "exists" in said.lower():
            return "already on the reader"
        raise SendError(f"The reader refused the file ({ex.code}{': ' + said if said else ''}).")
    except (OSError, urllib.error.URLError):
        raise SendError("Couldn't reach the Xteink. Open its Wi-Fi transfer screen, make sure it's on the same "
                        "Wi-Fi, and try again.")
