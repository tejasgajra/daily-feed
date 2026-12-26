"""The Xteink shelf: EPUBs waiting for the e-reader.

Licorice, the X4's firmware, has no upload screen, but it can open an OPDS catalog on the home
network and download books from it. "Add to Xteink" saves the EPUB here, and /opds lists them.
"""
import hashlib, json, re, subprocess, threading, time
from datetime import datetime, timezone
from html import escape
from pathlib import Path

SHELF = Path(__file__).resolve().parent / "data" / "shelf"
INDEX = SHELF / "index.json"
KEEP = 60
_lock = threading.Lock()


def books():
    try:
        return json.loads(INDEX.read_text())
    except (OSError, ValueError):
        return []


def _write(items):
    SHELF.mkdir(parents=True, exist_ok=True)
    part = INDEX.with_suffix(f".{threading.get_ident()}")
    part.write_text(json.dumps(items, indent=1))
    part.replace(INDEX)


def add(title, url, data):
    """Put an EPUB on the shelf, newest first. Returns False if it was already there."""
    book_id = hashlib.sha256(url.encode()).hexdigest()[:12]
    with _lock:
        items = books()
        was_there = any(b["id"] == book_id for b in items)
        items = [b for b in items if b["id"] != book_id]
        SHELF.mkdir(parents=True, exist_ok=True)
        (SHELF / f"{book_id}.epub").write_bytes(data)
        items.insert(0, {"id": book_id, "title": title, "url": url, "added": time.time(), "size": len(data)})
        for old in items[KEEP:]:
            (SHELF / f"{old['id']}.epub").unlink(missing_ok=True)
        _write(items[:KEEP])
    return not was_there


def remove(book_id):
    with _lock:
        items = books()
        _write([b for b in items if b["id"] != book_id])
        (SHELF / f"{book_id}.epub").unlink(missing_ok=True)


def find(book_id):
    return next((b for b in books() if b["id"] == book_id), None)


def file_name(title):
    return (re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60].strip("-") or "article") + ".epub"


def lan_address():
    """The laptop's address on the home Wi-Fi, which the reader uses to reach the catalog.
    VPNs (such as Cloudflare WARP) and Docker add other addresses, so home-network ranges come first."""
    try:
        found = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        found = []
    ipv4 = [a for a in found if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", a)]
    for prefix in ("192.168.", "10."):
        for a in ipv4:
            if a.startswith(prefix):
                return a
    return ipv4[0] if ipv4 else "localhost"


def opds(base):
    """OPDS 1.2 acquisition feed of the shelf. base is like http://192.168.29.14:8787"""
    stamp = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = books()
    updated = stamp(items[0]["added"] if items else time.time())
    entries = "".join(f"""
  <entry>
    <title>{escape(b["title"])}</title>
    <id>urn:daily-reads:{b["id"]}</id>
    <updated>{stamp(b["added"])}</updated>
    <author><name>Daily Reads</name></author>
    <content type="text">{escape(b["url"])}</content>
    <link rel="http://opds-spec.org/acquisition" type="application/epub+zip" href="{base}/opds/{b["id"]}.epub"/>
  </entry>""" for b in items)
    return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:daily-reads:shelf</id>
  <title>Daily Reads</title>
  <updated>{updated}</updated>
  <author><name>Daily Reads</name></author>
  <link rel="self" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="{base}/opds"/>
  <link rel="start" type="application/atom+xml;profile=opds-catalog;kind=acquisition" href="{base}/opds"/>{entries}
</feed>
""".encode()
