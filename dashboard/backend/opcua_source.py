"""OPC-UA-Quellen fuer das Gas-Monitoring.

Manche Anlagen messen ihren Gasverbrauch selbst und stellen ihn per OPC UA bereit —
aktuell die beiden MBraun-Gasreinigungen PS01/PS02, deren Werte ueber den OPC-UA-
Server ihrer S7-1500 kommen. Dieses Modul liest deren
Verbrauchszaehler AUSSCHLIESSLICH LESEND aus und reicht den Zuwachs an das Backend
weiter, das ihn genauso verbucht wie den `total`-Zaehler eines ESPHome-
Durchflussmessers (Stunden-Buckets, Live-Status, Alarme, Export).

Zaehlerlogik der SPS (aus Stichproben im Dezember 2026 abgeleitet):

    <Zaehler>.Month_act    laufender Monatsverbrauch in m3; zaehlt im 1-s-Takt hoch
                           und wird am Monatsersten um 0:00 SPS-Zeit genullt
    <Zaehler>.Month_last   Endstand des Vormonats
    <Zaehler>.Day_act / Week_act   dieselbe Summe mit Tages-/Wochen-Reset
    <Zaehler>.Gesammt      NICHT verwenden: REAL-Summe, die bei grossen Staenden
                           einfriert (Zuwachs pro Sekunde < float32-Aufloesung)
    r*F*-Momentanwerte     NICHT verwenden: das Gas fliesst stossweise, die Werte
                           stehen fast immer auf 0

Gelesen wird deshalb der Monatszaehler; verbucht werden seine positiven
Differenzen. Faellt der Wert (Monatswechsel), wird ueber Month_last der Rest des
alten Monats nachgetragen — so geht auch dann nichts verloren, wenn das Backend
waehrend des Wechsels nicht lief. Der Momentan-Durchfluss fuer die Live-Anzeige
ergibt sich aus Zuwachs / Abfrageintervall.

Die Adresse des Servers steht bewusst NICHT im Repository: sie wird in der
Administration eingetragen und liegt nur in der lokalen config.json.

Konfiguration: config.json -> "opcua" (siehe config.json.example); Ein/Aus, URL,
Intervall und die Auswahl der Quellen sind in der Administration (Tab "OPC UA")
einstellbar und greifen ohne Neustart.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
from typing import Callable

DEFAULT_INTERVAL_S = 15.0
# Zaehlereinheit der SPS ist m3 -> Nl (so rechnet das Dashboard durchgehend).
DEFAULT_NL_PER_UNIT = 1000.0
# Groesster plausibler Zuwachs zwischen zwei Abfragen (in Zaehlereinheiten, m3).
# Alles darueber gilt als Stoerwert und wird nicht verbucht (nur neue Basislinie).
DEFAULT_MAX_STEP = 50.0


def _mbraun(ps: str, key: str, label: str) -> dict:
    return {"id": f"mbraun-{ps.lower()}-{key.lower()}",
            "name": f"MBraun {ps} {label}",
            "node": f'ns=3;s="OPC_{ps}"."Con{key}"'}


# Gasverbrauchs-Zaehler der beiden Gasreinigungen (WG = Arbeitsgas, CG = Steuergas,
# FG = Regeneriergas). Kuehlwasser (ConCW) und Strom (ConPower) bleiben aussen vor.
DEFAULT_SOURCES = [
    _mbraun("PS01", "WG", "Arbeitsgas"),
    _mbraun("PS01", "CG", "Steuergas"),
    _mbraun("PS01", "FG", "Regeneriergas"),
    _mbraun("PS02", "WG", "Arbeitsgas"),
    _mbraun("PS02", "CG", "Steuergas"),
    _mbraun("PS02", "FG", "Regeneriergas"),
]

_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FIELD_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def _num(raw, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v):
        return default
    return min(hi, max(lo, v))


def normalize(raw) -> dict:
    """Konfigurationsblock "opcua" pruefen und mit Standardwerten auffuellen.

    Fehlt der Block (Bestands-config.json), gelten die eingebauten MBraun-Quellen,
    die Abfrage bleibt aber aus, bis sie in der Administration eingeschaltet wird.
    """
    raw = raw if isinstance(raw, dict) else {}
    src_raw = raw.get("sources")
    if not isinstance(src_raw, list):
        src_raw = DEFAULT_SOURCES
    sources, seen = [], set()
    for s in src_raw:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id", "")).strip()
        node = str(s.get("node", "")).strip()
        act = str(s.get("act") or "Month_act").strip()
        prev = str(s.get("prev") if s.get("prev") is not None else "Month_last").strip()
        if (not _SID_RE.match(sid) or sid in seen or not node
                or not _FIELD_RE.match(act) or (prev and not _FIELD_RE.match(prev))):
            continue
        seen.add(sid)
        sources.append({
            "id": sid,
            "name": str(s.get("name") or sid).strip()[:80] or sid,
            "node": node,
            "act": act,                    # laufender Periodenzaehler
            "prev": prev,                  # Endstand der Vorperiode ("" = nicht nutzen)
            "nl_per_unit": _num(s.get("nl_per_unit"), DEFAULT_NL_PER_UNIT, 1e-9, 1e9),
            "max_step": _num(s.get("max_step"), DEFAULT_MAX_STEP, 1e-9, 1e9),
            "enabled": bool(s.get("enabled", True)),
        })
    return {
        "enabled": bool(raw.get("enabled", False)),
        "url": str(raw.get("url") or "").strip(),    # nur lokal konfiguriert
        "interval_s": _num(raw.get("interval_s"), DEFAULT_INTERVAL_S, 5.0, 3600.0),
        "sources": sources,
    }


def state_key(src: dict) -> str:
    """Kennung des gelesenen Zaehlers — aendert sie sich, gilt der alte Stand nicht mehr."""
    return f'{src["node"]}|{src["act"]}|{src["prev"]}'


def counter_step(last_act: float | None, last_prev: float | None,
                 act: float, prev: float | None, max_step: float) -> tuple[float, str | None]:
    """Zuwachs eines periodisch genullten Zaehlers seit der letzten Abfrage.

    Rueckgabe (zuwachs, ereignis) in Zaehlereinheiten:
      baseline     erste Abfrage — nur Basislinie, nichts verbuchen
      None         normaler Zuwachs (act >= last_act)
      rollover     Periodenwechsel: der Vorperioden-Endstand hat sich geaendert und
                   liegt nicht unter dem letzten Stand -> Rest der alten Periode
                   (prev - last_act) plus Stand der neuen (act)
      reset        Zaehler gefallen, aber kein passender Vorperioden-Endstand
                   (Hand-Reset, SPS-Neustart) -> nur der neue Stand zaehlt
      implausible  Zuwachs ueber max_step -> Stoerwert, nichts verbuchen
    """
    if last_act is None:
        return 0.0, "baseline"
    if act >= last_act:
        delta, event = act - last_act, None
    elif (prev is not None and last_prev is not None and prev != last_prev
          and prev >= last_act):
        delta, event = (prev - last_act) + act, "rollover"
    else:
        delta, event = act, "reset"
    if delta > max_step:
        return 0.0, "implausible"
    return delta, event


def _signature(cfg: dict) -> str:
    """Alles, was eine neue Verbindung bzw. neue Knotenliste erfordert."""
    return json.dumps([cfg["url"], cfg["interval_s"],
                       [(s["id"], state_key(s), s["nl_per_unit"], s["max_step"])
                        for s in cfg["sources"] if s["enabled"]]])


class _Reconfigure(Exception):
    """Konfiguration geaendert -> Verbindung mit neuen Einstellungen neu aufbauen."""


class OpcuaPoller(threading.Thread):
    """Hintergrund-Thread: haelt eine OPC-UA-Sitzung und fragt die Zaehler zyklisch ab.

    get_cfg()                      -> normalisierte Konfiguration (wird laufend neu gelesen)
    load_state(sid)                -> {"key", "last_act", "last_prev"} oder None
    on_sample(src, delta_nl, flow_nl_min, act, prev, event)
                                   -> Zuwachs verbuchen + Stand sichern
    """

    def __init__(self, get_cfg: Callable[[], dict],
                 load_state: Callable[[str], dict | None],
                 on_sample: Callable[..., None]) -> None:
        super().__init__(daemon=True, name="opcua-poller")
        self._get_cfg = get_cfg
        self._load_state = load_state
        self._on_sample = on_sample
        self._last_log = ("", 0.0)
        self.status: dict = {"available": True, "enabled": False, "connected": False,
                             "url": None, "error": None, "error_at": None,
                             "last_ok": None, "sources": {}}

    def snapshot(self) -> dict:
        for _ in range(3):                 # der Abfrage-Thread schreibt parallel
            try:
                return json.loads(json.dumps(self.status))
            except RuntimeError:
                time.sleep(0.01)
        return {"available": True, "enabled": False, "connected": False, "sources": {}}

    # ------------------------------------------------------------- intern
    def _log_error(self, msg: str) -> None:
        """Gleiche Fehlermeldung hoechstens alle 30 min ins Log (Retry laeuft staendig)."""
        last, ts = self._last_log
        now = time.time()
        if msg != last or now - ts > 1800:
            print(f"[opcua] {msg}")
            self._last_log = (msg, now)

    def run(self) -> None:
        try:
            import asyncua  # noqa: F401
        except ImportError:
            self.status["available"] = False
            print("[opcua] asyncua nicht installiert – OPC-UA-Quellen aus "
                  "(pip install asyncua).")
            return
        # asyncua meldet jeden fehlgeschlagenen Verbindungsversuch selbst; die
        # Fehler stehen bereits im Status und (gedrosselt) im Log.
        logging.getLogger("asyncua").setLevel(logging.CRITICAL)
        while True:
            try:
                asyncio.run(self._main())
            except Exception as exc:                   # noqa: BLE001
                self._log_error(f"Abfrage-Thread neu gestartet: {type(exc).__name__}: {exc}")
                time.sleep(10)

    async def _main(self) -> None:
        from asyncua import Client, ua
        backoff = 5.0
        while True:
            cfg = self._get_cfg()
            srcs = [s for s in cfg["sources"] if s["enabled"]]
            self.status.update(enabled=cfg["enabled"], url=cfg["url"])
            if not cfg["enabled"] or not srcs:
                self.status.update(connected=False, error=None, error_at=None)
                await asyncio.sleep(2)
                continue
            if not cfg["url"]:
                self.status.update(connected=False, error="keine Server-URL eingetragen",
                                   error_at=self.status.get("error_at") or int(time.time()))
                await asyncio.sleep(2)
                continue
            sig = _signature(cfg)
            client = Client(cfg["url"], timeout=10)
            try:
                await asyncio.wait_for(client.connect(), 25)
                self.status.update(connected=True, error=None, error_at=None)
                self._last_log = ("", 0.0)
                print(f"[opcua] verbunden mit {cfg['url']} – {len(srcs)} Zähler, "
                      f"Abfrage alle {cfg['interval_s']:g} s")
                backoff = 5.0
                active = {s["id"] for s in srcs}
                for sid in [k for k in self.status["sources"] if k not in active]:
                    self.status["sources"].pop(sid, None)
                nodes, track = [], {}
                for s in srcs:
                    fields = [s["act"]] + ([s["prev"]] if s["prev"] else [])
                    nodes += [client.get_node(ua.NodeId.from_string(f'{s["node"]}."{f}"'))
                              for f in fields]
                    st = self._load_state(s["id"])
                    track[s["id"]] = (dict(st) if st and st.get("key") == state_key(s)
                                      else {"last_act": None, "last_prev": None})
                while True:
                    t0 = time.monotonic()
                    dvs = await asyncio.wait_for(
                        client.read_attributes(nodes, ua.AttributeIds.Value), 25)
                    self._process(srcs, dvs, track)
                    self.status["last_ok"] = int(time.time())
                    while time.monotonic() - t0 < cfg["interval_s"]:
                        await asyncio.sleep(1)
                        new = self._get_cfg()
                        if not new["enabled"] or _signature(new) != sig:
                            raise _Reconfigure
            except _Reconfigure:
                print("[opcua] Konfiguration geändert – Verbindung wird neu aufgebaut")
            except Exception as exc:                   # noqa: BLE001
                msg = f"{type(exc).__name__}: {exc}".rstrip(": ")
                self.status.update(error=msg, error_at=int(time.time()))
                self._log_error(f"{cfg['url']} nicht lesbar ({msg}) – neuer Versuch läuft")
                # Wartezeit bis zum naechsten Versuch — endet sofort, wenn in der
                # Administration etwas geaendert (URL korrigiert, abgeschaltet) wurde.
                t_end = time.monotonic() + backoff
                while time.monotonic() < t_end:
                    await asyncio.sleep(1)
                    new = self._get_cfg()
                    if not new["enabled"] or _signature(new) != sig:
                        backoff = 2.5
                        break
                backoff = min(backoff * 2, 120.0)
            finally:
                self.status["connected"] = False
                try:
                    await asyncio.wait_for(client.disconnect(), 5)
                except Exception:                      # noqa: BLE001
                    pass

    @staticmethod
    def _value(dv) -> float | None:
        """Gelesenen Wert als nichtnegative, endliche Zahl — sonst None."""
        try:
            if dv.StatusCode is not None and not dv.StatusCode.is_good():
                return None
            v = float(dv.Value.Value)
        except (AttributeError, TypeError, ValueError):
            return None
        return v if math.isfinite(v) and v >= 0 else None

    def _process(self, srcs: list[dict], dvs: list, track: dict[str, dict]) -> None:
        now_m, now = time.monotonic(), int(time.time())
        i = 0
        for s in srcs:
            act = self._value(dvs[i])
            prev = self._value(dvs[i + 1]) if s["prev"] else None
            i += 2 if s["prev"] else 1
            info = self.status["sources"].setdefault(s["id"], {})
            if act is None:
                info.update(error="Zähler nicht lesbar", error_at=now)
                self._log_error(f'{s["id"]}: {s["node"]}."{s["act"]}" nicht lesbar')
                continue
            st = track[s["id"]]
            delta, event = counter_step(st.get("last_act"), st.get("last_prev"),
                                        act, prev, s["max_step"])
            dt = now_m - st["t"] if st.get("t") is not None else None
            delta_nl = delta * s["nl_per_unit"]
            # Live-Durchfluss nur ueber ein normales Abfrageintervall mitteln; nach
            # einer Luecke waere der Mittelwert irrefuehrend.
            flow = delta_nl / (dt / 60.0) if dt and 0 < dt <= 300 and event is None else 0.0
            try:
                self._on_sample(s, delta_nl, flow, act, prev, event)
            except Exception as exc:                   # noqa: BLE001
                # Stand NICHT fortschreiben: der Zuwachs wird bei der naechsten
                # Abfrage erneut berechnet und dann verbucht.
                info.update(error=f"Verbuchen fehlgeschlagen: {exc}", error_at=now)
                self._log_error(f'{s["id"]}: Verbuchen fehlgeschlagen: {exc}')
                continue
            st.update(last_act=act, last_prev=prev, t=now_m)
            info.update(value=act, at=now, error=None, error_at=None,
                        event=event or info.get("event"))
            if event in ("rollover", "reset", "implausible"):
                print(f'[opcua] {s["id"]}: {event} (Zähler {act:g}, Vorperiode {prev}, '
                      f'verbucht {delta_nl:.1f} Nl)')
