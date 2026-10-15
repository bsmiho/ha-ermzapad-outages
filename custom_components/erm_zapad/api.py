"""Client for the public ERM Запад (ЧЕЗ) outage information service.

The official page at https://info.ermzapad.bg/webint/vok/avplan.php is JS
driven. The two POST actions below are what the page itself calls when you
enter a measurement point number (точка на измерване / ITN):

  * action=viewitn_plan  -> planned outages for the next 48 hours
  * action=viewitn       -> currently registered (planned or unplanned) outage

A 16-character number (32Z...) is a measurement point (POD) and must be sent as
``pod`` with ``viewpod``/``viewpod_plan``; a 12-character number is sent as
``itn`` with ``viewitn``/``viewitn_plan``.

Large planned works are NOT reported by the per-number lookup. They are only
published as daily PDF schedules (action=showpdf / showdocid) listing whole
settlements, so the planned check also matches the settlement of the number
(action=chkca) against those PDFs.

The service is forgiving: an unknown ITN simply returns the "no outage"
message, so responses are parsed by looking for known "nothing registered"
phrases and treating everything else as an active outage report.
"""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .const import (
    API_URL,
    CURRENT_USER,
    ERROR_PREFIX,
    SCHEDULE_DAYS_AHEAD,
    STATE_NO_OUTAGE,
    USER_PAGE_URL,
)

_LOGGER = logging.getLogger(__name__)

NO_OUTAGE_MARKERS = (
    "няма планирани прекъсвания",
    "няма регистрирано",
    "няма данни",
    "не са регистрирани",
)

_DATE_RE = re.compile(r"\d{2}\.\d{2}\.\d{4}(?:[ Т]\d{2}:\d{2})?")

_DOC_RE = re.compile(
    r"previewdoc\((\d+)\)[^>]*>[^<]*</a>\s*<span[^>]*>(\d{2}\.\d{2}\.\d{4})"
)
_USER_RE = re.compile(r"action=viewitn&user='\+'([A-Za-z0-9]+)'")
_SCHEDULE_RE = re.compile(
    r"община\s+(?P<muni>.+?)\s+За индивидуална"
    r"|Част от\s+(?P<place>.+?)\s+"
    r"(?P<d1>\d{2}\.\d{2}\.\d{4})\s+(?P<t1>\d{2}:\d{2})\s+"
    r"(?P<d2>\d{2}\.\d{2}\.\d{4})\s+(?P<t2>\d{2}:\d{2})",
    re.S,
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip(" .,").upper()


def _split_place(text: str) -> tuple[str, str]:
    """Split 'МУСАЧЕВО, ОБЩ. ЕЛИН ПЕЛИН' into (name, municipality)."""
    parts = re.split(r",?\s*ОБЩ\.?\s*", _norm(text), maxsplit=1)
    name = parts[0].strip(" ,.")
    muni = parts[1].strip(" ,.") if len(parts) > 1 else ""
    return name, muni


def _same_muni(a: str, b: str) -> bool:
    a = a.replace("/ГРАД", "").strip()
    b = b.replace("/ГРАД", "").strip()
    return not a or not b or a in b or b in a


def match_schedule(text: str, locality: str) -> list[tuple[str, str, str]]:
    """Return (place, begin, end) rows of a schedule text matching locality."""
    want_name, want_muni = _split_place(locality)
    if not want_name:
        return []
    hits: list[tuple[str, str, str]] = []
    header_muni = ""
    for m in _SCHEDULE_RE.finditer(text):
        if m.group("muni"):
            header_muni = _norm(m.group("muni"))
            continue
        name, muni = _split_place(m.group("place"))
        if name != want_name:
            continue
        if not _same_muni(want_muni, muni or header_muni):
            continue
        hits.append(
            (
                _norm(m.group("place")),
                f"{m.group('d1')} {m.group('t1')}",
                f"{m.group('d2')} {m.group('t2')}",
            )
        )
    return hits


def _dt(value: str) -> datetime:
    return datetime.strptime(value, "%d.%m.%Y %H:%M")


@dataclass
class OutageInfo:
    """Parsed result of a single API check."""

    state: str = STATE_NO_OUTAGE  # human readable summary (HA sensor state)
    begin: str | None = None
    end: str | None = None
    raw: str = ""

    @property
    def has_outage(self) -> bool:
        return self.state != STATE_NO_OUTAGE and not self.state.startswith(ERROR_PREFIX)


def _clean(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _parse(raw: str) -> OutageInfo:
    text = _clean(raw)
    low = text.lower()
    if any(marker in low for marker in NO_OUTAGE_MARKERS):
        return OutageInfo()
    dates = _DATE_RE.findall(text)
    info = OutageInfo(state=text[:400], raw=text)
    if dates:
        info.begin = dates[0]
        if len(dates) > 1:
            info.end = dates[1]
    return info


def _friendly_error(exc: Exception) -> str:
    """Return a short, human-friendly error string for the sensor state.

    Avoids leaking raw exception/URL noise into the HA UI.
    """
    msg = str(exc).strip()
    if not msg:
        msg = type(exc).__name__
    msg = re.sub(r"https?://\S+", "<URL>", msg)
    msg = re.sub(r"\s+", " ", msg)
    return msg[:120]


class ErmZapadClient:
    """Minimal urllib-based client for the avplan.php service."""

    def __init__(self, itn: str, session=None) -> None:
        self._itn = itn.strip()
        self._session = session  # kept for parity; urllib is used
        self._is_pod = len(self._itn) == 16
        self._locality: str | None = None

    def _post_raw(self, fields: dict[str, str]) -> bytes:
        import urllib.parse
        import urllib.request

        req = urllib.request.Request(
            API_URL,
            data=urllib.parse.urlencode(fields).encode(),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    def _post(self, action: str, user: str) -> str:
        key = "pod" if self._is_pod else "itn"
        act = action.replace("itn", "pod") if self._is_pod else action
        raw = self._post_raw(
            {key: self._itn, "action": act, "user": user, "lat": "", "lon": ""}
        )
        return raw.decode("utf-8-sig", "replace")

    def _current_user(self) -> str:
        """Token embedded in the official page; fall back to the constant."""
        import urllib.request

        try:
            req = urllib.request.Request(
                USER_PAGE_URL, headers={"User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                m = _USER_RE.search(resp.read().decode("utf-8-sig", "replace"))
            if m:
                return m.group(1)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not read user token from page: %s", exc)
        return CURRENT_USER

    def _get_locality(self) -> str | None:
        if self._locality is None:
            data = json.loads(
                self._post_raw({"action": "chkca", "itn": self._itn}).decode(
                    "utf-8-sig", "replace"
                )
            )
            cas = data.get("ca") or []
            if cas:
                loc = str(cas[0]).strip()
                if loc.startswith(self._itn):
                    loc = loc[len(self._itn):]
                self._locality = _norm(loc)
        return self._locality

    def _schedule_texts(self) -> list[tuple[str, str]]:
        """(date, text) of the PDF schedules from today for a few days."""
        from io import BytesIO

        from pypdf import PdfReader

        listing = self._post_raw({"action": "showpdf"}).decode("utf-8-sig", "replace")
        today = datetime.now().date()
        last = today + timedelta(days=SCHEDULE_DAYS_AHEAD)
        out: list[tuple[str, str]] = []
        for doc_id, day in _DOC_RE.findall(listing):
            d = datetime.strptime(day, "%d.%m.%Y").date()
            if not today <= d <= last:
                continue
            pdf = self._post_raw({"action": "showdocid", "doc_id": doc_id})
            reader = PdfReader(BytesIO(pdf))
            out.append((day, "\n".join(p.extract_text() or "" for p in reader.pages)))
        return out

    def _planned_from_schedule(self) -> OutageInfo:
        locality = self._get_locality()
        if not locality:
            return OutageInfo()
        now = datetime.now()
        found: list[tuple[datetime, str, str, str]] = []
        for _day, text in self._schedule_texts():
            for place, begin, end in match_schedule(text, locality):
                if _dt(end) >= now:
                    found.append((_dt(begin), place, begin, end))
        if not found:
            return OutageInfo()
        found.sort()
        _, place, begin, end = found[0]
        more = f" (+{len(found) - 1} още)" if len(found) > 1 else ""
        state = f"Планирано прекъсване: {place}, {begin} – {end}{more}"
        return OutageInfo(state=state, begin=begin, end=end, raw=state)

    def planned(self) -> OutageInfo:
        """Planned outages: per-number feed (48h) plus area PDF schedules."""
        feed: OutageInfo | None = None
        feed_err: Exception | None = None
        try:
            feed = _parse(self._post("viewitn_plan", ""))
        except Exception as exc:  # noqa: BLE001
            feed_err = exc
        if feed is not None and feed.has_outage:
            return feed
        try:
            sched = self._planned_from_schedule()
            if sched.has_outage:
                return sched
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("ERM Запад schedule check failed: %s", exc)
            if feed is None:
                feed_err = feed_err or exc
            else:
                return OutageInfo(state=f"{ERROR_PREFIX}: {_friendly_error(exc)}")
        if feed is None:
            return OutageInfo(state=f"{ERROR_PREFIX}: {_friendly_error(feed_err)}")
        return feed

    def current(self) -> OutageInfo:
        """Currently registered outage (planned or unplanned)."""
        try:
            return _parse(self._post("viewitn", self._current_user()))
        except Exception as exc:  # noqa: BLE001
            return OutageInfo(state=f"{ERROR_PREFIX}: {_friendly_error(exc)}")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
