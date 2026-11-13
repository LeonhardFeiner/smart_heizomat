"""Reads the HMI's "Meldungen" popup (WinCC alarm view) into structured rows
and keeps a persistent log of every message ever seen.

The popup only lists alarms that are *currently pending*: once acknowledged
on the panel they vanish, so the history has to be built by observation --
each (Typ, Nr, Datum, Zeit) row is logged the first time it's read, and a
"gone" record is written when a previously pending row is no longer listed.

The HMI's own clock runs ~25 min behind (seen 2026-11-13), so every record
carries both the HMI timestamp from the row and the Pi's time of sighting.
"""

import datetime
import json
import logging
import os
import re

import cv2
import pytesseract

from .ocr import DEBUG_DIR

logger = logging.getLogger(__name__)

LOG_DIR = os.path.join(DEBUG_DIR, "meldungen")
LOG_FILE = os.path.join(LOG_DIR, "meldungen.jsonl")
ACTIVE_FILE = os.path.join(LOG_DIR, "active.json")

# Alarm list body, 800x480 raw VNC frame. Each entry occupies a fixed 42 px
# slot (a long text wraps to a second line inside its slot); six fit.
ROW_TOP = 124
ROW_HEIGHT = 42
ROW_COUNT = 6
COLUMNS = {
    "typ": (3, 106),
    "nr": (108, 146),
    "zeit": (148, 218),
    "datum": (220, 302),
    "text": (304, 740),
}

# WinCC alarm indicator (white/yellow triangle box + dark counter bar) that the
# panel shows on top of every page -- even the screensaver -- while at least
# one alarm is pending. Tapping it opens the Meldungen popup.
INDICATOR_TAP = (752, 288)
_INDICATOR_BOX = (733, 268, 40, 40)
_INDICATOR_BAR = (731, 315, 44, 10)

_ZEIT_RE = re.compile(r"(\d{1,2})[:.](\d{2})[:.](\d{2})")
_DATUM_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")


def indicator_visible(img):
    if img is None:
        return False
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    x, y, w, h = _INDICATOR_BOX
    box_v = hsv[y : y + h, x : x + w, 2].mean()
    x, y, w, h = _INDICATOR_BAR
    bar = hsv[y : y + h, x : x + w]
    return box_v > 170 and bar[:, :, 2].mean() < 130 and bar[:, :, 1].mean() < 100


def _cell(img, y0, x0, x1, lines):
    crop = img[y0 + 2 : y0 + (ROW_HEIGHT - 2 if lines == 2 else 22), x0:x1]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    if gray.mean() < 128:  # selected row: white text on blue
        gray = 255 - gray
    if float(gray.std()) < 12:
        return None  # blank cell
    gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return cv2.copyMakeBorder(bw, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)


def _ocr(img, psm, whitelist=None):
    cfg = f"--psm {psm} --oem 3"
    if whitelist:
        cfg += f" -c tessedit_char_whitelist={whitelist}"
    return pytesseract.image_to_string(img, lang="deu", config=cfg).strip()


def _clean(text):
    """Trims OCR edge noise: stray punctuation and a lone trailing letter
    picked up from the cell border ("Nicht gezündet r", "Motorschutz Einschub |")."""
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^[^\wÄÖÜäöü]+|[^\wÄÖÜäöü)]+$", "", text)
    text = re.sub(r"\s\w$", "", text)
    return text.strip()


def _normalize_typ(raw):
    t = _clean(raw)
    low = t.lower()
    if low.startswith("fehl"):
        return t if "fehler" in low else "Fehler"
    if low.startswith("warn") or "arnung" in low:
        return re.sub(r"^\S+", "Warnung", t)
    return t


def read_rows(img):
    """OCR every filled slot of an open Meldungen popup. Rows whose Nr/Zeit/
    Datum don't parse are returned with "ok": False so they get logged for
    review instead of silently dropped."""
    rows = []
    for i in range(ROW_COUNT):
        y0 = ROW_TOP + i * ROW_HEIGHT
        cells = {}
        typ_img = _cell(img, y0, *COLUMNS["typ"], lines=1)
        if typ_img is None:
            break  # list is top-aligned: first empty slot ends it
        cells["typ"] = _normalize_typ(_ocr(typ_img, 7))
        for key, wl in (("nr", "0123456789"), ("zeit", "0123456789:"), ("datum", "0123456789.")):
            c = _cell(img, y0, *COLUMNS[key], lines=1)
            cells[key] = _ocr(c, 7, wl) if c is not None else ""
        c = _cell(img, y0, *COLUMNS["text"], lines=2)
        text = _ocr(c, 6) if c is not None else ""
        cells["text"] = _clean(text.replace("-\n", ""))

        zeit = _ZEIT_RE.search(cells["zeit"])
        datum = _DATUM_RE.search(cells["datum"])
        hmi_ts = None
        if zeit and datum:
            try:
                hmi_ts = datetime.datetime(
                    int(datum[3]), int(datum[2]), int(datum[1]),
                    int(zeit[1]), int(zeit[2]), int(zeit[3]),
                ).isoformat()
            except ValueError:
                pass
        nr = int(cells["nr"]) if cells["nr"].isdigit() else None
        rows.append({
            "typ": cells["typ"],
            "nr": nr,
            "text": cells["text"],
            "hmi_zeit": hmi_ts,
            "ok": nr is not None and hmi_ts is not None,
            "raw": None if (nr is not None and hmi_ts) else cells,
        })
    return rows


_last_unreadable = None


def _key(row):
    return f"{row['nr']}|{row['hmi_zeit']}"


def _load_active():
    try:
        with open(ACTIVE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def record(rows, img, source):
    """Diffs the freshly read rows against the last pending set and appends
    "neu"/"weg" records to the JSONL log. Saves the screenshot once whenever
    something new shows up. Returns (new rows, gone rows)."""
    os.makedirs(LOG_DIR, exist_ok=True)
    now = datetime.datetime.now().replace(microsecond=0)
    previous = _load_active()
    current = {_key(r): r for r in rows if r["ok"]}

    new = [r for k, r in current.items() if k not in previous]
    gone = [r for k, r in previous.items() if k not in current]
    # A row that failed to parse might be one of the "previous" ones misread;
    # only trust disappearances when the whole list parsed cleanly.
    if any(not r["ok"] for r in rows):
        gone = []
        current.update({k: r for k, r in previous.items() if k not in current})

    global _last_unreadable
    unreadable = [r for r in rows if not r["ok"]]
    if unreadable and _last_unreadable and (now - _last_unreadable).total_seconds() < 3600:
        unreadable = []  # the popup reappears every few hours; one sample per hour is plenty
    elif unreadable:
        _last_unreadable = now

    shot = None
    if new or unreadable:
        shot = f"{now:%Y-%m-%d_%H%M%S}.png"
        cv2.imwrite(os.path.join(LOG_DIR, shot), img)

    with open(LOG_FILE, "a") as f:
        for r in new:
            f.write(json.dumps({"ereignis": "neu", "gesehen": now.isoformat(), "quelle": source,
                                "screenshot": shot, **{k: r[k] for k in ("typ", "nr", "text", "hmi_zeit")}},
                               ensure_ascii=False) + "\n")
        for r in gone:
            f.write(json.dumps({"ereignis": "weg", "gesehen": now.isoformat(), "quelle": source,
                                **{k: r[k] for k in ("typ", "nr", "text", "hmi_zeit")}},
                               ensure_ascii=False) + "\n")
        for r in unreadable:
            f.write(json.dumps({"ereignis": "unlesbar", "gesehen": now.isoformat(), "quelle": source,
                                "screenshot": shot, "raw": r["raw"]}, ensure_ascii=False) + "\n")

    with open(ACTIVE_FILE, "w") as f:
        json.dump(current, f, ensure_ascii=False, indent=1)

    for r in new:
        logger.info(f"Neue Meldung: {r['typ']} {r['nr']} {r['hmi_zeit']} {r['text']}")
    for r in gone:
        logger.info(f"Meldung weg: {r['typ']} {r['nr']} {r['hmi_zeit']} {r['text']}")
    return new, gone


def mark_none_pending(source):
    """No indicator on screen = nothing pending; close out the active set."""
    if _load_active():
        return record([], None, source)
    return [], []
