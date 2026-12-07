"""Turn a mail attachment into text the agent can read a fact or a figure out of.

The email bot used to skip attachments outright, which quietly excluded the
places a lot of the facts actually live: a monthly metrics sheet is an xlsx, a
deck or a pre-read arrives as a PDF, a P&L is a spreadsheet, and "see attached"
is a whole update.

Everything here is stdlib plus, for PDFs, poppler's `pdftotext` when the box
has it. xlsx/docx/pptx are all zip-of-XML, so they need no dependency at all -
and not adding one keeps the server's surface small and keeps this readable
without a virtualenv.

Two things are deliberately NOT attempted:

  * OCR. A scanned or image-only PDF comes back named as unreadable rather than
    as empty text, because "no figure in this deck" and "I could not read this
    deck" must never look the same to whoever is deciding whether to ask.
  * Semantic reduction. A spreadsheet is rendered whole, as tab-separated rows
    with its sheet names, because the trap in these files is a neighbouring
    column, not a missing one - a stale copy-pasted "YTD" column can sit right
    beside the good year-over-year table, and only the layout tells you which is
    which.

    extracts, images = read_all(mail_message)
"""

import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib

log = logging.getLogger("attachments")

# Per attachment and in total. Generous on purpose: a deck is the single most
# figure-dense thing that arrives, and truncating it in the middle is how you
# read a Q2 restatement and miss the Q3 one.
MAX_CHARS = 200_000
MAX_TOTAL_CHARS = 500_000
# Base64 inflates by a third and the API's ceiling is 5MB per image.
MAX_IMAGE_BYTES = 3_500_000
MAX_IMAGES = 8

IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif",
               "image/webp": "webp"}
TEXTUAL = re.compile(r"^(text/|application/(json|csv|xml))")


def _truncate(text, name):
    if len(text) <= MAX_CHARS:
        return text
    return (text[:MAX_CHARS]
            + f"\n\n[... {name}: {len(text) - MAX_CHARS:,} more characters not shown]")


# ---------------------------------------------------------------------- pdf

def _pdf_pdftotext(data):
    """poppler, which gets columns right. `-layout` matters: a financial table
    read without it interleaves the columns into one unreadable stream."""
    if not shutil.which("pdftotext"):
        return None
    tmp = tempfile.mkdtemp(prefix="crm-pdf-")
    try:
        src = os.path.join(tmp, "in.pdf")
        with open(src, "wb") as fh:
            fh.write(data)
        p = subprocess.run(["pdftotext", "-layout", src, "-"],
                           capture_output=True, text=True, timeout=120)
        return p.stdout if p.returncode == 0 and p.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_PDF_ESCAPES = {"n": "\n", "r": "\n", "t": "\t", "b": "", "f": "", "(": "(",
                ")": ")", "\\": "\\"}


def _pdf_string(raw):
    out, i = [], 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            if nxt.isdigit():
                octal = raw[i + 1:i + 4]
                out.append(chr(int(octal, 8) % 256))
                i += 1 + len(octal)
                continue
            out.append(_PDF_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _pdf_fallback(data):
    """A text extractor for when poppler is not installed.

    Inflates each content stream and walks the text operators. It gets no font
    encodings, no reading order beyond the operators' own, and nothing at all
    out of a scanned page - but it reliably recovers the numbers and their
    labels from a normally-generated PDF, which is what this is for. Marked
    approximate wherever it is used so nobody mistakes its output for a clean
    read.
    """
    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        blob = m.group(1)
        for attempt in (blob, blob.strip(b"\r\n")):
            try:
                blob = zlib.decompress(attempt)
                break
            except zlib.error:
                continue
        try:
            text = blob.decode("latin-1")
        except UnicodeDecodeError:
            continue
        if "Tj" not in text and "TJ" not in text:
            continue
        out = []
        for op in re.finditer(r"\((?:[^()\\]|\\.)*\)|<[0-9A-Fa-f\s]+>|\bT[jJ*dD]\b|\bET\b",
                              text):
            tok = op.group(0)
            if tok.startswith("("):
                out.append(_pdf_string(tok[1:-1]))
            elif tok.startswith("<"):
                hexed = re.sub(r"\s", "", tok[1:-1])
                if len(hexed) % 2 == 0:
                    try:
                        out.append(bytes.fromhex(hexed).decode("latin-1"))
                    except ValueError:
                        pass
            elif tok in ("Td", "TD", "T*", "ET"):
                out.append("\n")
        chunk = re.sub(r"\n{3,}", "\n\n", "".join(out))
        if chunk.strip():
            chunks.append(chunk)
    return "\n".join(chunks)


def read_pdf(data, name):
    text = _pdf_pdftotext(data)
    if text:
        return text, None
    text = _pdf_fallback(data)
    if text.strip():
        return text, ("read without poppler, so the layout is approximate - check any "
                      "figure against its label before using it")
    return "", ("no text could be extracted; it is probably a scan or image-only PDF. "
                "There is no OCR here, so treat this as UNREAD, not as empty")


# ------------------------------------------------------- zip-of-xml documents

def _xml_text(node, sep=""):
    return sep.join(t for t in node.itertext())


def _local(tag):
    return tag.rsplit("}", 1)[-1]


# Untrusted archives: an xlsx/docx/pptx is a zip anyone can mail the bot. Cap what one
# member may decompress to (a zip bomb stops here), and ignore cell references past
# Excel's own last column (XFD = 16384): a forged "ZZZZZZZZZZ1" would otherwise make
# the row renderer loop over billions of empty columns.
_ZIP_MEMBER_MAX = 50 * 1024 * 1024
_XLSX_MAX_COL = 16384


def _zread(z, name):
    """_zread(z, name), refusing a member that inflates past _ZIP_MEMBER_MAX."""
    if z.getinfo(name).file_size > _ZIP_MEMBER_MAX:
        raise ValueError(f"{name}: inflates past {_ZIP_MEMBER_MAX} bytes; not reading it")
    with z.open(name) as f:
        data = f.read(_ZIP_MEMBER_MAX + 1)
    if len(data) > _ZIP_MEMBER_MAX:
        raise ValueError(f"{name}: inflates past {_ZIP_MEMBER_MAX} bytes; not reading it")
    return data


def read_xlsx(data, name):
    """Every sheet as tab-separated rows, blank cells kept in place.

    Positions are preserved rather than compacted because a spreadsheet's
    meaning is positional: a figure two columns right of its label is a
    different figure. Formula cells give their cached value, which is what the
    company saw.
    """
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(_zread(z, "xl/sharedStrings.xml"))
            shared = [_xml_text(si) for si in root if _local(si.tag) == "si"]

        titles = {}
        if "xl/workbook.xml" in names:
            wb = ET.fromstring(_zread(z, "xl/workbook.xml"))
            for i, sheet in enumerate(s for s in wb.iter() if _local(s.tag) == "sheet"):
                rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
                titles[rid or f"#{i}"] = sheet.get("name", f"Sheet{i + 1}")

        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            for rel in ET.fromstring(_zread(z, "xl/_rels/workbook.xml.rels")):
                rels[rel.get("Id")] = "xl/" + rel.get("Target", "").lstrip("/")

        out = []
        sheet_paths = sorted(n for n in names
                             if n.startswith("xl/worksheets/") and n.endswith(".xml"))
        by_path = {rels.get(rid): title for rid, title in titles.items() if rels.get(rid)}
        for path in sheet_paths:
            title = by_path.get(path, os.path.basename(path)[:-4])
            rows_out = []
            root = ET.fromstring(_zread(z, path))
            for row in (r for r in root.iter() if _local(r.tag) == "row"):
                cells = {}
                width = 0
                for c in (c for c in row if _local(c.tag) == "c"):
                    ref = c.get("r", "")
                    col = re.match(r"([A-Z]+)", ref)
                    idx = 0
                    for ch in (col.group(1) if col else "A"):
                        idx = idx * 26 + (ord(ch) - 64)
                        if idx > _XLSX_MAX_COL:
                            break
                    if idx > _XLSX_MAX_COL:
                        continue  # past Excel's last column: hostile or corrupt
                    v = next((x for x in c if _local(x.tag) == "v"), None)
                    is_str = next((x for x in c if _local(x.tag) == "is"), None)
                    if c.get("t") == "s" and v is not None:
                        try:
                            val = shared[int(v.text)]
                        except (ValueError, IndexError):
                            val = ""
                    elif is_str is not None:
                        val = _xml_text(is_str)
                    else:
                        val = (v.text or "") if v is not None else ""
                    cells[idx] = val.replace("\t", " ").replace("\n", " ")
                    width = max(width, idx)
                if any(cells.values()):
                    rows_out.append("\t".join(cells.get(i, "") for i in range(1, width + 1)))
            if rows_out:
                out.append(f"--- sheet: {title} ---\n" + "\n".join(rows_out))
    return "\n\n".join(out), None


def read_docx(data, name):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(_zread(z, "word/document.xml"))
    paras = [_xml_text(p) for p in root.iter() if _local(p.tag) == "p"]
    return "\n".join(p for p in paras if p.strip()), None


def read_pptx(data, name):
    """Slide by slide, numbered, because a deck's figures are cited by slide."""
    out = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted((n for n in z.namelist()
                         if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)", n).group(1)))
        for i, path in enumerate(slides, 1):
            root = ET.fromstring(_zread(z, path))
            lines = [_xml_text(p) for p in root.iter() if _local(p.tag) == "p"]
            body = "\n".join(line for line in lines if line.strip())
            if body:
                out.append(f"--- slide {i} ---\n{body}")
    return "\n\n".join(out), None


def read_text(data, name):
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc), None
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "decoded with replacements"


READERS = {
    "pdf": read_pdf, "xlsx": read_xlsx, "xlsm": read_xlsx, "xltx": read_xlsx,
    "docx": read_docx, "dotx": read_docx, "pptx": read_pptx, "potx": read_pptx,
    "csv": read_text, "tsv": read_text, "txt": read_text, "md": read_text,
    "json": read_text, "xml": read_text, "eml": read_text,
}


# ------------------------------------------------------------------ the walk

def _kind(filename, ctype):
    ext = os.path.splitext(filename or "")[1].lstrip(".").lower()
    if ext in READERS:
        return ext
    if ctype in IMAGE_TYPES:
        return "image"
    if ctype and TEXTUAL.match(ctype):
        return "txt"
    return ext or "unknown"


def read_one(filename, ctype, data):
    """One attachment -> {name, kind, chars, text|note} or an image block."""
    kind = _kind(filename, ctype)
    if kind == "image":
        if len(data) > MAX_IMAGE_BYTES:
            return {"name": filename, "kind": "image",
                    "note": f"image is {len(data) / 1e6:.1f}MB, over the {MAX_IMAGE_BYTES / 1e6:.1f}MB "
                            f"limit, so it was not attached to the turn"}
        return {"name": filename, "kind": "image", "image": data, "media_type": ctype}
    reader = READERS.get(kind)
    if not reader:
        return {"name": filename, "kind": kind or "unknown",
                "note": f"no reader for this type ({ctype or 'unknown'}, "
                        f"{len(data) / 1e3:.0f}KB) - it was NOT read"}
    try:
        text, note = reader(data, filename)
    except Exception as exc:  # a malformed file must not take the mail down
        log.warning("attachment %s (%s) failed: %s", filename, kind, exc)
        return {"name": filename, "kind": kind,
                "note": f"could not be parsed ({exc.__class__.__name__}) - NOT read"}
    if not text.strip():
        return {"name": filename, "kind": kind,
                "note": note or "parsed but held no text - treat as UNREAD"}
    return {"name": filename, "kind": kind, "text": _truncate(text, filename),
            "chars": len(text), "note": note}


def read_all(msg):
    """Every attachment on a message, as (text_blocks, image_blocks).

    Walks the same MIME tree the body walk does, but takes the parts that one
    skips. An attached message/rfc822 - the shape a forward-of-a-forward
    arrives in - is descended into, so a deck attached to a forwarded mail is
    still found.
    """
    texts, images, budget = [], [], MAX_TOTAL_CHARS
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        disp = part.get_content_disposition()
        filename = part.get_filename() or ""
        ctype = (part.get_content_type() or "").lower()
        if disp != "attachment" and not (filename and ctype in IMAGE_TYPES):
            continue  # inline text alternatives belong to the body walk
        try:
            data = part.get_payload(decode=True)
        except Exception:
            data = None
        if not data:
            continue
        got = read_one(filename or f"unnamed.{ctype.split('/')[-1]}", ctype, data)
        if "image" in got:
            if len(images) < MAX_IMAGES:
                images.append(got)
            else:
                texts.append({**{k: v for k, v in got.items() if k != "image"},
                              "note": f"more than {MAX_IMAGES} images; this one was dropped"})
            continue
        if got.get("text"):
            if budget <= 0:
                got = {"name": got["name"], "kind": got["kind"],
                       "note": "the attachment budget was already spent on earlier files "
                               "- this one was NOT read"}
            else:
                got["text"] = _truncate(got["text"][:budget], got["name"])
                budget -= len(got["text"])
        texts.append(got)
    return texts, images


def render(texts):
    """The extracts as one block for the prompt, unreadable files named.

    A file that could not be read is listed as loudly as one that could. The
    agent's next move differs completely between "the deck doesn't say" and "I
    never saw the deck", and only this distinction tells it which it is.
    """
    if not texts:
        return ""
    out = ["", "===== ATTACHMENTS ====="]
    unread = [t for t in texts if not t.get("text")]
    for t in texts:
        if t.get("text"):
            head = f"----- {t['name']} ({t['kind']}, {t['chars']:,} chars"
            head += f"; {t['note']}" if t.get("note") else ""
            out.append(head + ") -----")
            out.append(t["text"])
    if unread:
        out.append("----- NOT read -----")
        for t in unread:
            out.append(f"  {t['name']}: {t.get('note', 'unreadable')}")
        out.append("What was asked about may be in one of those. Say so rather than "
                   "reporting that the mail didn't contain it.")
    return "\n".join(out)
