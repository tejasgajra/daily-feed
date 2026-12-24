"""Turn a web article into an EPUB or PDF sized for a small e-reader."""
import html, io, ipaddress, json, re, socket, subprocess, tempfile, uuid, zipfile
import urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from PIL import Image

UA = "daily-reads/0.1 (personal feed reader)"
MAX_IMAGES, IMAGE_BOX = 15, (480, 720)
Image.MAX_IMAGE_PIXELS = 40_000_000


class ExportError(Exception):
    """Shown to the reader as is."""


# ---------- fetching ----------
def check_public(url):
    """Pages choose their own image and redirect addresses, so never let one reach this home network."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ExportError("That link is not a web page.")
    for info in socket.getaddrinfo(u.hostname, u.port or 443, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ExportError("That link points to a private address.")


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, limit=15_000_000, timeout=25):
    url = urllib.parse.quote(url, safe=":/?#[]@!$&'()*+,;=%~")
    check_public(url)
    opener = urllib.request.build_opener(SafeRedirect)
    with opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
        body = r.read(limit + 1)
        if len(body) > limit:
            raise ExportError("That page is too large to export.")
        return body, r.headers.get_content_type(), r.geturl()


# ---------- extracting: an article is a list of (kind, value) blocks ----------
INLINE = {"b": "b", "strong": "b", "i": "i", "em": "i", "code": "tt", "kbd": "tt", "samp": "tt", "sub": "sub", "sup": "sup"}
HEADS = {"h1": "h2", "h2": "h2", "h3": "h3", "h4": "h3", "h5": "h3", "h6": "h3"}
SKIP = {"script", "style", "nav", "footer", "aside", "form", "button", "noscript", "iframe", "svg", "template",
        "select", "input", "textarea", "video", "audio", "dialog"}
JUNK = re.compile(r"(^|[\s_-])(comments?|share|sharing|social|related|newsletter|subscribe|promo|advert\w*|ads?|cookie\w*|"
                  r"sidebar|(mega|sub|main|nav|mobile)-?menu\S*|breadcrumbs?|recirc\w*|popup|modal|paywall)($|[\s_-])", re.I)


def inline(node):
    """Text of a node as markup limited to b, i, tt, sub and sup, which both EPUB and Pango understand."""
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        return html.escape(html.unescape(str(node)), quote=False)
    if node.name in SKIP:
        return ""
    if node.name == "math":
        return html.escape(node.get("alttext") or node.get_text(" "), quote=False)
    if node.name == "br":
        return " "
    inner = "".join(inline(c) for c in node.children)
    tag = INLINE.get(node.name)
    return f"<{tag}>{inner}</{tag}>" if tag and inner.strip() else inner


def tidy(s):
    return re.sub(r"\s+", " ", s).strip()


def plain(markup):
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def image_url(img, base):
    src = img.get("data-src") or img.get("data-original") or img.get("src") or ""
    srcset = img.get("srcset") or img.get("data-srcset")
    if (not src or src.startswith("data:")) and srcset:
        src = srcset.split(",")[0].split()[0] if srcset.split() else ""
    return urllib.parse.urljoin(base, src) if src and not src.startswith("data:") else None


def walk(node, base, out):
    run = []

    def flush():
        text = tidy("".join(run))
        run.clear()
        if plain(text).strip():
            out.append(("p", text))

    for c in node.children:
        if isinstance(c, NavigableString):
            run.append(inline(c))
            continue
        n = c.name
        if n in SKIP:
            continue
        if n in HEADS:
            flush()
            text = tidy(plain(inline(c))).rstrip("#¶ ")
            if text:
                out.append((HEADS[n], html.escape(text, quote=False)))
        elif n == "pre":
            flush()
            out.append(("pre", html.escape(c.get_text().strip("\n"), quote=False)))
        elif n == "img":
            flush()
            if image_url(c, base):
                out.append(("img", image_url(c, base)))
        elif n == "tr":
            flush()
            cells = [tidy(inline(x)) for x in c.find_all(["td", "th"], recursive=False)]
            if any(cells):
                out.append(("p", " | ".join(cells)))
        elif n in ("ul", "ol"):
            flush()
            for i, li in enumerate(c.find_all("li", recursive=False), 1):
                sub = []
                walk(li, base, sub)
                for j, (k, v) in enumerate(sub):
                    out.append(("li", (f"{i}. " if n == "ol" else "• ") + v) if j == 0 and k == "p" else (k, v))
        elif n in ("blockquote", "figcaption"):
            flush()
            sub = []
            walk(c, base, sub)
            out.extend(("quote", v) if k == "p" else (k, v) for k, v in sub)
        elif c.find(["p", "div", "img", "pre", "ul", "ol", "table", "h1", "h2", "h3", "h4", "blockquote", "figure", "section"]) \
                or n in ("p", "div", "section", "article", "figure", "table", "tbody", "main", "header"):
            flush()
            walk(c, base, out)
        else:
            run.append(inline(c))
    flush()


def main_node(soup):
    """The element holding most of the paragraph text."""
    for t in soup.find_all(True):
        if t.decomposed or t.name in ("html", "body", "article", "main"):
            continue
        label = " ".join([c for c in t.get("class") or [] if not re.search(r"[:\[(]|(^|-)(with|has|no)-", c)] + [t.get("id") or ""])
        if t.find(["main", "h1"]):  # badly nested pages can leave the whole article inside a menu
            continue
        if t.name in SKIP or t.get("aria-hidden") == "true" and t.name != "span" or \
                (JUNK.search(label) and len(t.get_text()) < 0.4 * len(soup.get_text())):
            t.decompose()
    scores = {}
    for p in soup.find_all(["p", "pre", "li"]):
        if p.name == "li" and p.find(["p", "div", "li"]):
            continue
        n = len(p.get_text(" ", strip=True))
        links = sum(len(a.get_text(" ", strip=True)) for a in p.find_all("a"))
        if n < 40 or links > n / 2:  # menus and link lists are not the article
            continue
        for depth, a in enumerate(p.parents):
            if depth > 4 or not isinstance(a, Tag) or a.name in ("html", "[document]"):
                break
            scores[id(a)] = (scores.get(id(a), (0,))[0] + n / (1 + depth * 0.35), a)
    best = max(scores.values(), key=lambda s: s[0])[1] if scores else soup.body or soup
    arts = [a for a in soup.find_all("article") if len(a.get_text()) > 0.6 * len(best.get_text())]
    node = max(arts, key=lambda a: len(a.get_text())) if arts else best
    # Some sites wrap every paragraph in its own box, so no single box holds the article.
    def prose(n):
        return sum(len(p.get_text()) for p in n.find_all("p"))
    whole = soup.find("main") or soup.body
    return whole if whole and prose(node) < 0.5 * prose(whole) else node


def from_html(body, base):
    soup = BeautifulSoup(body, "lxml")
    out = []
    walk(main_node(soup), base, out)
    seen, blocks = set(), []
    for k, v in out:
        if k in ("p", "img", "quote") and v in seen:
            continue
        seen.add(v)
        blocks.append((k, v))
    return blocks


def page_title(body):
    soup = BeautifulSoup(body, "lxml")
    meta = soup.find("meta", attrs={"property": "og:title"}) or soup.find("meta", attrs={"name": "twitter:title"})
    for t in (meta and meta.get("content"), soup.h1 and soup.h1.get_text(" "), soup.title and soup.title.get_text(" ")):
        if t and tidy(t):
            return tidy(t)[:200]
    return None


def from_pdf(body):
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "a.pdf"
        f.write_bytes(body)
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(f), "-"], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "\n", text)
    paras = (tidy(re.sub(r"(\w)-\n(\w)", r"\1\2", p)) for p in re.split(r"\n\s*\n", text))
    return [("p", html.escape(p, quote=False)) for p in paras if len(p) > 2]


def from_hn(item_id):
    item = json.loads(fetch(f"https://hn.algolia.com/api/v1/items/{item_id}")[0])
    blocks = from_fragment(item.get("text"))
    replies = [c for c in item.get("children", []) if c.get("text")][:25]
    if replies:
        blocks.append(("h2", "Top-level comments"))
    for c in replies:
        blocks += [("h3", html.escape(c.get("author") or "", quote=False))] + from_fragment(c["text"])
    return blocks


def from_fragment(s):
    out = []
    walk(BeautifulSoup(f"<div>{s or ''}</div>", "lxml").body, "https://news.ycombinator.com/", out)
    return out


def length(blocks):
    return sum(len(plain(v)) for k, v in blocks if k != "img")


def load(url):
    """(blocks, original PDF bytes or None, page title or None)"""
    hn = re.match(r"https://news\.ycombinator\.com/item\?id=(\d+)$", url)
    if hn:
        item = json.loads(fetch(f"https://hn.algolia.com/api/v1/items/{hn[1]}")[0])
        return from_hn(hn[1]), None, item.get("title")
    paper = re.match(r"https://huggingface\.co/papers/([\d.]+)$", url) or re.match(r"https?://arxiv\.org/(?:abs|pdf|html)/([\d.]+)", url)
    if paper:
        pdf, title = None, None
        try:
            body, _, final = fetch(f"https://arxiv.org/html/{paper[1]}")
            blocks, title = from_html(body, final), page_title(body)
        except Exception:
            blocks = []
        if length(blocks) < 3000:
            pdf = fetch(f"https://arxiv.org/pdf/{paper[1]}", 40_000_000)[0]
            blocks = from_pdf(pdf)
        return blocks, pdf, title
    body, kind, final = fetch(url, 40_000_000)
    if kind == "application/pdf" or body[:5] == b"%PDF-":
        return from_pdf(body), body, None
    if "html" not in kind:
        raise ExportError("That link is not an article.")
    return from_html(body, final), None, page_title(body)


def load_images(blocks):
    """Replace image addresses with small greyscale JPEGs; drop the ones that fail."""
    out, count = [], 0
    for k, v in blocks:
        if k != "img":
            out.append((k, v))
            continue
        if count >= MAX_IMAGES:
            continue
        try:
            im = Image.open(io.BytesIO(fetch(v, 12_000_000, 12)[0]))
            if im.width < 120 or im.height < 60:
                continue
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
            im = im.convert("L")
            im.thumbnail(IMAGE_BOX)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=80)
            out.append(("img", buf.getvalue()))
            count += 1
        except Exception:
            continue
    return out


# ---------- EPUB ----------
def make_epub(title, source, url, blocks):
    e = html.escape
    images, body = [], []
    for k, v in blocks:
        if k == "img":
            images.append(v)
            body.append(f'<div class="pic"><img src="img{len(images)}.jpg" alt=""/></div>')
            continue
        v = v.replace("<tt>", "<code>").replace("</tt>", "</code>")
        body.append({"li": f'<p class="li">{v}</p>', "quote": f"<blockquote><p>{v}</p></blockquote>",
                     "pre": f"<pre>{v}</pre>"}.get(k) or f"<{k}>{v}</{k}>")
    now, uid = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), uuid.uuid5(uuid.NAMESPACE_URL, url)
    page = (f'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml">'
            f'<head><title>{e(title)}</title><link rel="stylesheet" type="text/css" href="style.css"/></head><body>'
            f'<h1>{e(title)}</h1><p class="src">{e(source)}</p>{"".join(body)}<p class="src">{e(url)}</p></body></html>')
    nav = (f'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" '
           f'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Contents</title></head><body>'
           f'<nav epub:type="toc"><ol><li><a href="article.xhtml">{e(title)}</a></li></ol></nav></body></html>')
    ncx = (f'<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head>'
           f'<meta name="dtb:uid" content="urn:uuid:{uid}"/></head><docTitle><text>{e(title)}</text></docTitle><navMap>'
           f'<navPoint id="n1" playOrder="1"><navLabel><text>{e(title)}</text></navLabel><content src="article.xhtml"/></navPoint></navMap></ncx>')
    items = "".join(f'<item id="img{i}" href="img{i}.jpg" media-type="image/jpeg"/>' for i in range(1, len(images) + 1))
    opf = (f'<?xml version="1.0" encoding="utf-8"?>\n<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
           f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:uuid:{uid}</dc:identifier>'
           f'<dc:title>{e(title)}</dc:title><dc:creator>{e(source)}</dc:creator><dc:language>en</dc:language>'
           f'<meta property="dcterms:modified">{now}</meta></metadata><manifest>'
           f'<item id="a" href="article.xhtml" media-type="application/xhtml+xml"/><item id="c" href="style.css" media-type="text/css"/>'
           f'<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
           f'<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>{items}</manifest>'
           f'<spine toc="ncx"><itemref idref="a"/></spine></package>')
    css = ("body{margin:0 .3em}h1{font-size:1.4em}h2{font-size:1.2em}h3{font-size:1.05em}p{margin:0 0 .7em}"
           ".src{font-size:.8em}.li{margin-left:1em}blockquote{margin:0 0 .7em 1em;font-style:italic}"
           "pre{white-space:pre-wrap;font-size:.8em}.pic{text-align:center;margin:.7em 0}img{max-width:100%}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        for name, data in (("book.opf", opf), ("article.xhtml", page), ("nav.xhtml", nav), ("toc.ncx", ncx), ("style.css", css)):
            z.writestr("OEBPS/" + name, data)
        for i, data in enumerate(images, 1):
            z.writestr(f"OEBPS/img{i}.jpg", data)
    return buf.getvalue()


# ---------- PDF ----------
def make_pdf(title, source, url, blocks):
    import cairo, gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo
    W, H, M = 298, 420, 20  # A6, in points
    buf = io.BytesIO()
    surface = cairo.PDFSurface(buf, W, H)
    surface.set_metadata(cairo.PDFMetadata.TITLE, title)
    cr = cairo.Context(surface)
    y = M
    esc = lambda s: html.escape(s, quote=False)
    flow = [("h1", esc(title)), ("src", esc(source))] + blocks + [("src", esc(url))]
    fonts = {"h1": "Noto Serif Bold 16", "h2": "Noto Serif Bold 13", "h3": "Noto Serif Bold 11", "src": "Noto Sans 7.5",
             "pre": "Noto Sans Mono 7", "quote": "Noto Serif Italic 10"}
    for k, v in flow:
        if k == "img":
            im = Image.open(io.BytesIO(v)).convert("RGB")
            png = io.BytesIO()
            im.save(png, "PNG")
            png.seek(0)
            scale = min((W - 2 * M) / im.width, (H - 2 * M) / im.height, 0.75)
            if y + im.height * scale > H - M:
                cr.show_page()
                y = M
            cr.save()
            cr.translate((W - im.width * scale) / 2, y)
            cr.scale(scale, scale)
            cr.set_source_surface(cairo.ImageSurface.create_from_png(png))
            cr.paint()
            cr.restore()
            y += im.height * scale + 8
            continue
        indent = 12 if k in ("li", "quote") else 0
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription(fonts.get(k, "Noto Serif 10")))
        layout.set_width((W - 2 * M - indent) * Pango.SCALE)
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_line_spacing(1.15)
        try:
            ok = Pango.parse_markup(v, -1, "\0")[0]
        except Exception:
            ok = False
        layout.set_markup(v, -1) if ok else layout.set_text(plain(v), -1)
        cr.set_source_rgb(0, 0, 0)
        if k in ("h2", "h3") and y > H - M - 50:
            cr.show_page()
            y = M
        it, top = layout.get_iter(), None
        while True:
            _, rect = it.get_line_extents()
            h = rect.height / Pango.SCALE
            if y + h > H - M and y > M:
                cr.show_page()
                y = M
            cr.move_to(M + indent + rect.x / Pango.SCALE, y + it.get_baseline() / Pango.SCALE - rect.y / Pango.SCALE)
            PangoCairo.show_layout_line(cr, it.get_line_readonly())
            y += h
            if not it.next_line():
                break
        y += 3 if k in ("h2", "h3") else 6
    cr.show_page()
    surface.finish()
    return buf.getvalue()


def export(title, source, url, fmt):
    """title and source may be None for a pasted link: the page's own title and the site's name are used."""
    try:
        blocks, pdf, found = load(url)
    except ExportError:
        raise
    except Exception as ex:
        if isinstance(ex, socket.gaierror) or isinstance(getattr(ex, "reason", None), socket.gaierror):
            raise ExportError("Couldn't find that website. Check the link for typos.")
        raise ExportError(f"The site did not let the newspaper open this article ({type(ex).__name__}: {ex}).")
    title = title or found or urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1] or url
    source = source or urllib.parse.urlsplit(url).hostname.removeprefix("www.")
    if fmt == "pdf" and pdf:
        return pdf, title
    if length(blocks) < 500:
        raise ExportError("Only a small part of this article is readable without its own site, often because of a paywall "
                          "or because it is a video or app. Open the link instead.")
    blocks = [(k, v) for k, v in blocks if not (k in ("h2", "h3") and plain(v).casefold() == title.casefold())]
    blocks = load_images(blocks)
    return (make_epub if fmt == "epub" else make_pdf)(title, source, url, blocks), title
