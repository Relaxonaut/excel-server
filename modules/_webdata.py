"""Web-Datenabruf für die Depot-Engine (Standardbibliothek, optional curl_cffi).

Quellen, alle ohne API-Key:
- Yahoo Finance (inoffiziell): Kurse, Namen, Börsenwährung, Instrumenttyp, Aktiensplits,
  historische Schlusskurse. ISIN -> Börsensymbol über die Yahoo-Suche.
- EZB-Referenzkurse über api.frankfurter.dev: Wechselkurse, aktuell und historisch.

Alles ist fehlertolerant: Schlägt ein Abruf fehl, kommt None zurück und eine Meldung landet in
WebData.notes. Die Engine rechnet dann mit den manuell eingetragenen Werten weiter.

Empfohlen: `pip install curl_cffi`. Yahoo beantwortet reine Python-Anfragen teils mit HTTP 429;
curl_cffi tritt wie ein echter Chrome-Browser auf und kommt meist durch.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:  # optional, aber empfohlen
    from curl_cffi import requests as _cffi
except Exception:  # ImportError oder nicht ladbare Binärdatei
    _cffi = None

YAHOO_SEARCH = "https://query1.finance.yahoo.com/v1/finance/search"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
ECB_FX = "https://api.frankfurter.dev/v1/"

TIMEOUT = 8                  # Sekunden pro Anfrage
LIVE_TTL = 15 * 60           # aktuelle Kurse/Kurse nach 15 Minuten neu holen
DAY_TTL = 24 * 3600
FOREVER_TTL = 30 * DAY_TTL   # historische Werte ändern sich nicht mehr
MAX_WORKERS = 6

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json",
}

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

# Bevorzugte Börsenplätze mit EUR-Handel (Reihenfolge = Vorrang)
EUR_SUFFIXES = (".DE", ".F", ".AS", ".PA", ".MI", ".SG", ".MC", ".VI", ".BR", ".LS", ".HE", ".IR", ".BE", ".DU", ".MU", ".HM", ".HA")

# Kursnotierung in Unterwährung (Pence usw.) -> (Hauptwährung, Faktor)
MINOR_UNITS = {"GBp": ("GBP", 0.01), "GBX": ("GBP", 0.01), "ZAc": ("ZAR", 0.01), "ILA": ("ILS", 0.01)}

# Yahoo-Instrumenttyp -> Anlageklasse der Engine. ETF/Fonds -> AKTIENFONDS ist eine Annahme!
TYPE_MAP = {"EQUITY": "AKTIE", "ETF": "AKTIENFONDS", "MUTUALFUND": "AKTIENFONDS"}

_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def _cached(key, ttl, loader):
    """Ergebnis von loader() für ttl Sekunden merken. Fehlschläge (None) werden nicht gemerkt."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    value = loader()
    if value is not None:
        with _CACHE_LOCK:
            _CACHE[key] = (now, value)
    return value


def _http_json(url):
    if _cffi is not None:
        response = _cffi.get(url, impersonate="chrome", timeout=TIMEOUT)
        if response.status_code != 200:
            raise urllib.error.HTTPError(url, response.status_code, "HTTP-Fehler", None, None)
        return response.json()
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def _utc_midnight(day: dt.date) -> int:
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())


def _day_of(stamp) -> dt.date:
    return dt.datetime.fromtimestamp(int(stamp), dt.timezone.utc).date()


class WebData:
    """Sammelt Web-Abrufe für einen Berechnungslauf und merkt sich Meldungen."""

    def __init__(self):
        self.notes: list[str] = []
        self._notes_lock = threading.Lock()

    # ------------------------------------------------------------------ Grundlagen
    def note(self, text: str) -> None:
        with self._notes_lock:
            if text not in self.notes:
                self.notes.append(text)

    def _fetch(self, url, label, quiet=False):
        try:
            return _http_json(url)
        except urllib.error.HTTPError as exc:
            hint = " (Yahoo-Ratenlimit/Blockade – später erneut versuchen oder curl_cffi installieren)" if exc.code == 429 else ""
            if not quiet:
                self.note(f"{label}: HTTP {exc.code}{hint}")
        except Exception as exc:  # Netzwerkschicht: Timeout, DNS, TLS, kaputtes JSON ...
            if not quiet:
                self.note(f"{label}: {type(exc).__name__}: {exc}")
        return None

    def map_parallel(self, func, items):
        """func für jedes Element parallel ausführen -> {element: ergebnis oder None}."""
        items = list(dict.fromkeys(items))
        if not items:
            return {}

        def guarded(item):
            try:
                return func(item)
            except Exception as exc:  # ein kaputter Datensatz darf nicht die ganze Rechnung killen
                self.note(f"{item}: unerwarteter Fehler beim Web-Abruf ({type(exc).__name__}: {exc})")
                return None

        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(items))) as pool:
            return dict(zip(items, pool.map(guarded, items)))

    # ------------------------------------------------------------------ Wechselkurse
    def fx_to_eur(self, currency, day=None):
        """EUR pro 1 Einheit Fremdwährung (EZB-Referenzkurs). day=None oder heute -> aktuell.

        An Wochenenden/Feiertagen liefert die API den letzten Handelstag davor."""
        currency = (currency or "EUR").upper()
        if currency == "EUR":
            return 1.0
        if day is not None and day >= dt.date.today():
            day = None
        stamp = day.isoformat() if day else "latest"
        ttl = LIVE_TTL if day is None else FOREVER_TTL

        def load():
            for index, query in enumerate((f"base={currency}&symbols=EUR", f"from={currency}&to=EUR")):
                data = self._fetch(f"{ECB_FX}{stamp}?{query}", f"Wechselkurs {currency}/EUR ({stamp})", quiet=index == 0)
                try:
                    return float(data["rates"]["EUR"])
                except (TypeError, KeyError, ValueError):
                    continue
            return None

        return _cached(("fx", currency, stamp), ttl, load)

    # ------------------------------------------------------------------ Yahoo Finance
    def _chart(self, symbol, params, ttl):
        url = f"{YAHOO_CHART}{urllib.parse.quote(symbol)}?{urllib.parse.urlencode(params)}"

        def load():
            data = self._fetch(url, f"Yahoo {symbol}")
            try:
                return data["chart"]["result"][0]
            except (TypeError, KeyError, IndexError):
                return None

        return _cached(("chart", url), ttl, load)

    def _search(self, isin):
        url = f"{YAHOO_SEARCH}?{urllib.parse.urlencode({'q': isin, 'quotesCount': 10, 'newsCount': 0})}"

        def load():
            data = self._fetch(url, f"Yahoo-Suche {isin}")
            try:
                return data["quotes"] or None
            except (TypeError, KeyError):
                return None

        quotes = _cached(("search", isin), DAY_TTL, load) or []
        symbols = [q["symbol"] for q in quotes if q.get("symbol") and q.get("quoteType") in (None, "EQUITY", "ETF", "MUTUALFUND")]

        def rank(symbol):
            suffix = "." + symbol.rsplit(".", 1)[1].upper() if "." in symbol else ""
            return EUR_SUFFIXES.index(suffix) if suffix in EUR_SUFFIXES else 50

        return sorted(symbols, key=rank)  # stabil: gleiche Ränge behalten die Yahoo-Reihenfolge

    def symbol_info(self, asset_id):
        """Yahoo-Symbol + Stammdaten (Währung, Name, Typ). Bevorzugt Börsenplätze mit EUR-Notierung."""

        def load():
            candidates = self._search(asset_id) if ISIN_RE.match(asset_id) else [asset_id]
            fallback = None
            for symbol in candidates[:5]:
                result = self._chart(symbol, {"range": "5d", "interval": "1d"}, LIVE_TTL)
                meta = (result or {}).get("meta") or {}
                if meta.get("regularMarketPrice") is None:
                    continue
                info = {
                    "symbol": symbol,
                    "currency": meta.get("currency") or "EUR",
                    "name": meta.get("longName") or meta.get("shortName") or asset_id,
                    "instrument": str(meta.get("instrumentType") or "").upper(),
                }
                if info["currency"] == "EUR":
                    return info
                fallback = fallback or info
            return fallback

        return _cached(("symbol", asset_id), DAY_TTL, load)

    def splits(self, asset_id, start, end):
        """Aktiensplits mit start < Datum <= end als [(Datum, Faktor)]; Faktor = neue/alte Aktien."""
        info = self.symbol_info(asset_id)
        if not info or start >= end:
            return []
        params = {
            "period1": _utc_midnight(start), "period2": _utc_midnight(end + dt.timedelta(days=1)),
            "interval": "1d", "events": "div,splits",
        }
        result = self._chart(info["symbol"], params, 6 * 3600)
        found = []
        for item in (((result or {}).get("events") or {}).get("splits") or {}).values():
            try:
                day = _day_of(item["date"])
                factor = float(item["numerator"]) / float(item["denominator"])
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                continue
            if start < day <= end and factor > 0 and abs(factor - 1) > 1e-9:
                found.append((day, factor))
        return sorted(found)

    @staticmethod
    def _last_close(result, day):
        try:
            stamps = result["timestamp"]
            closes = result["indicators"]["quote"][0]["close"]
        except (TypeError, KeyError, IndexError):
            return None, None
        for stamp, close in zip(reversed(stamps), reversed(closes)):
            if close is not None and _day_of(stamp) <= day:
                return float(close), _day_of(stamp)
        return None, None

    def price_eur(self, asset_id, day=None):
        """Kurs in EUR. day in der Vergangenheit -> Schlusskurs des letzten Handelstags <= day."""
        info = self.symbol_info(asset_id)
        if not info:
            self.note(f"{asset_id}: bei Yahoo Finance nichts gefunden (ISIN/Symbol prüfen).")
            return None
        today = dt.date.today()
        historical = day is not None and day < today
        price_day = None
        if not historical:
            result = self._chart(info["symbol"], {"range": "5d", "interval": "1d"}, LIVE_TTL)
            meta = (result or {}).get("meta") or {}
            native = meta.get("regularMarketPrice")
            if meta.get("regularMarketTime"):
                price_day = _day_of(meta["regularMarketTime"])
                if (today - price_day).days > 5:
                    self.note(f"{asset_id}: letzter Kurs ({info['symbol']}) ist vom {price_day.isoformat()} – Börsenplatz kaum gehandelt?")
        else:
            params = {"period1": _utc_midnight(day - dt.timedelta(days=10)), "period2": _utc_midnight(day + dt.timedelta(days=1)), "interval": "1d"}
            result = self._chart(info["symbol"], params, FOREVER_TTL)
            native, price_day = self._last_close(result, day)
            if native is not None:
                # Yahoo-Schlusskurse sind um SPÄTERE Splits bereinigt; die Engine rechnet am Stichtag
                # aber mit dem Bestand vor diesen Splits -> bereinigten Kurs zurückrechnen.
                for _, factor in self.splits(asset_id, day, today):
                    native *= factor
        if native is None:
            self.note(f"{asset_id}: kein Kurs von Yahoo erhalten ({info['symbol']}).")
            return None

        currency = info["currency"]
        unit = 1.0
        if currency in MINOR_UNITS:
            currency, unit = MINOR_UNITS[currency]
        rate = self.fx_to_eur(currency, day if historical else None)
        if rate is None:
            self.note(f"{asset_id}: Kurs in {currency}, aber Wechselkurs nach EUR fehlt.")
            return None
        return {
            "price_eur": round(float(native) * unit * rate, 6),
            "symbol": info["symbol"],
            "currency": info["currency"],
            "fx_to_eur": round(rate, 6),
            "price_day": price_day.isoformat() if price_day else None,
            "name": info["name"],
            "type": TYPE_MAP.get(info["instrument"]),
        }
