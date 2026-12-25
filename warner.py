#!/usr/bin/env python3
"""Naturgefahren-Warner Schweiz: prüft amtliche Quellen und schickt Push via ntfy.

Ein Aufruf = eine Prüfung. Der Stand (was wurde schon gemeldet) liegt in einer
JSON-Datei. Benötigt nur die Python-Standardbibliothek (ab 3.11).

Umgebungsvariablen: PLZ ("8001,3920"), NTFY_TOPIC, optional NTFY_SERVER, NTFY_TOKEN.
Die Ausgabe nennt absichtlich keine Orte: Logs öffentlicher Repos sind öffentlich.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HIER = Path(__file__).resolve().parent
PORTAL = "https://www.naturgefahren.ch"
ALERTSWISS = ("https://www.alert.swiss/content/alertswiss-internet/de/home/"
              "_jcr_content/polyalert.alertswiss_alerts.actual.json")
SLF = "https://aws.slf.ch/api/bulletin/caaml/de/json"
SLF_SEITE = "https://www.slf.ch/de/lawinenbulletin-und-schneesituation/"
SLF_STUFEN = {"low": 1, "moderate": 2, "considerable": 3, "high": 4, "very_high": 5}
KULANZ = 2 * 3600  # so lange darf nach Ablauf eine Folgewarnung auf sich warten lassen
ALERTSWISS_SEITE = "https://www.alert.swiss/de/home.html"

# Gefahr im Portal -> (Anzeigename, Symbol, Regionensysteme)
GEFAHREN = {
    "wind": ("Wind", "🌬️", ("warn",)),
    "thunderstorm": ("Gewitter", "⛈️", ("warn",)),
    "rain": ("Regen", "🌧️", ("warn",)),
    "snow": ("Schnee", "🌨️", ("warn",)),
    "slippery-roads": ("Strassenglätte", "🧊", ("warn",)),
    "heat-wave": ("Hitze", "🥵", ("warn",)),
    "frost": ("Frost", "🥶", ("warn",)),
    "forestfire": ("Waldbrandgefahr", "🔥", ("forestfire",)),
    "flood": ("Hochwasser", "🌊", ("hydro", "rivers", "lakes")),
    "avalanches": ("Lawinen", "🏔️", ("slf",)),
    "drought": ("Trockenheit", "🏜️", ("hydro",)),
    "earthquake": ("Erdbeben", "🫨", ("warn",)),
}
STUFEN = {1: "keine/geringe", 2: "mässige", 3: "erhebliche", 4: "grosse", 5: "sehr grosse"}
SCHWERE = {"unknown": 2, "minor": 1, "moderate": 2, "severe": 3}
SCHWERE_NAME = {1: "Information", 2: "Warnung", 3: "Alarm"}


class QuellenFehler(Exception):
    """Quelle nicht erreichbar oder Format unbekannt."""


class SendeFehler(Exception):
    """Push konnte nicht zugestellt werden."""


# ---------------------------------------------------------------- Hilfen

def http(url: str, daten: bytes | None = None, kopf: dict | None = None) -> bytes:
    kopf = {"User-Agent": "naturgefahren-warner/1.0", **(kopf or {})}
    for versuch in range(3):
        try:
            anfrage = urllib.request.Request(url, data=daten, headers=kopf)
            with urllib.request.urlopen(anfrage, timeout=25) as antwort:
                return antwort.read()
        except urllib.error.HTTPError as e:
            if (e.code < 500 and e.code != 429) or versuch == 2:
                raise
        except OSError:
            if versuch == 2:
                raise
        time.sleep(2 * (versuch + 1))
    raise AssertionError


def hole_json(url: str) -> dict:
    try:
        wert = json.loads(http(url))
    except (OSError, ValueError) as e:
        raise QuellenFehler(f"{type(e).__name__}: {e}") from e
    if not isinstance(wert, dict):
        raise QuellenFehler("unerwartetes Format")
    return wert


def klartext(wert) -> str:
    if isinstance(wert, dict):  # Alertswiss verpackt: {"title": {"title": "..."}}
        wert = next((v for v in wert.values() if isinstance(v, str)), "")
    if not isinstance(wert, str):
        return ""
    wert = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", wert, flags=re.I)
    wert = html.unescape(re.sub(r"<[^>]+>", " ", wert))
    zeilen = (re.sub(r"\s+", " ", z).strip() for z in wert.split("\n"))
    return "\n".join(z for z in zeilen if z)


def zeit(sekunden) -> str:
    return datetime.fromtimestamp(sekunden, ZoneInfo("Europe/Zurich")).strftime("%d.%m. %H:%M")


def ist_zahl(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


# ---------------------------------------------------------------- Geometrie

def abstand_km(punkt, ring) -> float:
    """Abstand Punkt–Polygon in km, 0 falls innerhalb (ebene Näherung, für die CH genau genug)."""
    lat0, lon0 = punkt
    kx = 111.32 * math.cos(math.radians(lat0))
    xy = [((lon - lon0) * kx, (lat - lat0) * 110.57) for lat, lon in ring]
    innen, bester = False, math.inf
    for (x1, y1), (x2, y2) in zip(xy, xy[1:] + xy[:1]):
        if (y1 > 0) != (y2 > 0) and x1 + (0 - y1) * (x2 - x1) / (y2 - y1) > 0:
            innen = not innen
        dx, dy = x2 - x1, y2 - y1
        laenge = dx * dx + dy * dy
        t = max(0.0, min(1.0, -(x1 * dx + y1 * dy) / laenge)) if laenge else 0.0
        bester = min(bester, math.hypot(x1 + t * dx, y1 + t * dy))
    return 0.0 if innen else bester


def betrifft(meldung: dict, ort: dict, umkreis: float) -> bool:
    """Liegt der Ort im Gebiet der Alertswiss-Meldung? Im Zweifel: ja."""
    if meldung.get("nationWide"):
        return True
    gebiete = [g for g in meldung.get("areas") or [] if isinstance(g, dict)]
    if not gebiete:
        return True
    for g in gebiete:
        geometrie = False
        try:
            for poly in g.get("polygons") or []:
                ring = [(float(a), float(b)) for a, b in poly["coordinates"]]
                if len(ring) < 3:
                    continue
                geometrie = True
                if any(abstand_km(p, ring) <= umkreis for p in ort["punkte"]):
                    return True
            for kreis in g.get("circles") or []:
                lat, lon = map(float, kreis["centerPosition"])
                radius = float(kreis["radius"])
                geometrie = True
                if any(abstand_km(p, [(lat, lon)]) <= radius + umkreis for p in ort["punkte"]):
                    return True
        except (KeyError, TypeError, ValueError):
            geometrie = False
        if not geometrie or not ort["punkte"]:
            kantone = {r.get("region") for r in g.get("regions") or [] if isinstance(r, dict)}
            if not kantone or not ort["kantone"] or kantone & set(ort["kantone"]):
                return True
    return False


# ---------------------------------------------------------------- Quellen
# Beide liefern {schlüssel: meldung}; meldung = titel, text, stufe, prio, link, ...

def lies_portal(orte: dict, cfg: dict, jetzt: float) -> dict:
    version = hole_json(f"{PORTAL}/product/output/versions.json").get("versioned/danger/v3")
    if not isinstance(version, str) or not version:
        raise QuellenFehler("Versionsangabe fehlt")
    roh = hole_json(f"{PORTAL}/product/output/versioned/danger/v3/version__{version}/de/dangers.json")
    return werte_portal_aus(roh, orte, cfg, jetzt)


def werte_portal_aus(roh: dict, orte: dict, cfg: dict, jetzt: float) -> dict:
    gefahren = roh.get("hazards")
    if not isinstance(gefahren, dict) or not set(gefahren) & set(GEFAHREN):
        raise QuellenFehler("keine Gefahrenliste gefunden")
    minimum = cfg["mindeststufe"]
    funde: dict = {}
    for art, eintraege in gefahren.items():
        if art == "avalanches":  # kommt ausführlicher direkt vom SLF
            continue
        name, symbol, systeme = GEFAHREN.get(art, (art, "⚠️", ("warn",)))
        for e in eintraege or []:
            if not isinstance(e, dict) or not isinstance(e.get("areas"), list):
                raise QuellenFehler(f"Eintrag bei {art} nicht lesbar")
            for plz, ort in orte.items():
                regionen = {r for s in systeme for r in ort["regionen"][s]}
                if not regionen & {a for a in e["areas"] if isinstance(a, int)}:
                    continue
                stufe = e.get("warnlevel")
                if not isinstance(stufe, int):
                    raise QuellenFehler(f"Warnstufe bei {art} nicht lesbar")
                ende, beginn = e.get("expires"), e.get("onset")
                if ist_zahl(ende) and ende < jetzt:
                    continue
                if stufe < minimum.get(art, minimum["standard"]):
                    continue
                ausblick = bool(e.get("is_outlook"))
                if ausblick and not cfg["ausblick"]:
                    continue
                schluessel = f"portal:{plz}:{art}:{'ausblick' if ausblick else 'warnung'}"
                bisher = funde.get(schluessel)
                if bisher and bisher["stufe"] >= stufe:
                    continue
                zeilen = [f"Stufe {stufe} von 5 ({STUFEN.get(stufe, '?')} Gefahr)"]
                if ist_zahl(beginn) and beginn > jetzt:
                    zeilen.append(f"Ab {zeit(beginn)}")
                if ist_zahl(ende):
                    zeilen.append(f"Gültig bis {zeit(ende)}")
                beschreibung = klartext(e.get("description"))
                if beschreibung:
                    zeilen += ["", beschreibung]
                zeilen += ["", "Quelle: www.naturgefahren.ch"]
                kopf = "Vorwarnung " if ausblick else ""
                prio = {1: 2, 2: 3, 3: 4}.get(stufe, 5)
                funde[schluessel] = {
                    "titel": f"{symbol} {kopf}{name} Stufe {stufe} – {ort['name']}",
                    "kurz": f"{kopf}{name} – {ort['name']}",
                    "text": "\n".join(zeilen), "stufe": stufe,
                    "prio": min(prio, 3) if ausblick else prio,
                    "link": PORTAL, "revision": "",
                    "beginn": beginn if ist_zahl(beginn) else None,
                    "ende": ende if ist_zahl(ende) else None,
                }
    return funde


def lies_slf(orte: dict, cfg: dict, jetzt: float) -> dict:
    return werte_slf_aus(hole_json(SLF), orte, cfg, jetzt)


def werte_slf_aus(roh: dict, orte: dict, cfg: dict, jetzt: float) -> dict:
    """Lawinenbulletin des SLF Davos (CAAML v6). Im Sommer ist die Liste leer."""
    if not isinstance(roh.get("bulletins"), list):
        raise QuellenFehler("keine Bulletinliste gefunden")
    minimum = cfg["mindeststufe"].get("avalanches", cfg["mindeststufe"]["standard"])
    funde: dict = {}
    for b in roh["bulletins"]:
        try:
            regionen = {int(r["regionID"].rpartition("-")[2]) for r in b["regions"]}
            betroffen = {p: o for p, o in orte.items() if regionen & set(o["regionen"]["slf"])}
            if not betroffen:
                continue
            beginn, ende = (datetime.fromisoformat(b["validTime"][k]).timestamp() for k in ("startTime", "endTime"))
            stufe = max((SLF_STUFEN[r["mainValue"]] for r in b["dangerRatings"]
                         if r["mainValue"] not in ("no_rating", "no_snow")), default=0)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise QuellenFehler(f"Bulletin nicht lesbar ({type(e).__name__})") from e
        if ende < jetzt or stufe < minimum:
            continue
        zeilen = [f"Stufe {stufe} von 5 ({STUFEN[stufe]} Gefahr)", f"Prognose {zeit(beginn)} bis {zeit(ende)}"]
        gesehen = set()
        for problem in b.get("avalancheProblems") or []:
            kern = klartext(((problem.get("customData") or {}).get("CH") or {}).get("coreZoneText"))
            text = klartext(problem.get("comment"))
            if (kern, text) not in gesehen:
                gesehen.add((kern, text))
                zeilen += [""] + [z for z in (kern, text) if z]
        if wetter := klartext((b.get("weatherForecast") or {}).get("comment")):
            zeilen += ["", "Schnee und Wind " + wetter]
        zeilen += ["", "Quelle: SLF Davos, www.slf.ch"]
        for plz, ort in betroffen.items():
            schluessel = f"slf:{plz}"
            if schluessel in funde and funde[schluessel]["stufe"] >= stufe:
                continue
            funde[schluessel] = {
                "titel": f"🏔️ Lawinen Stufe {stufe} – {ort['name']}", "kurz": f"Lawinen – {ort['name']}",
                "text": "\n".join(zeilen), "stufe": stufe, "prio": {1: 2, 2: 3, 3: 4}.get(stufe, 5),
                "link": SLF_SEITE, "revision": "", "beginn": beginn, "ende": ende}
    return funde


def lies_alertswiss(orte: dict, cfg: dict, jetzt: float) -> dict:
    return werte_alertswiss_aus(hole_json(ALERTSWISS), orte, cfg)


def werte_alertswiss_aus(roh: dict, orte: dict, cfg: dict) -> dict:
    if not isinstance(roh.get("alerts"), list):
        raise QuellenFehler("keine Meldungsliste gefunden")
    puls = roh.get("heartbeatAgeInMillis")
    if ist_zahl(puls) and puls > 3_600_000:
        raise QuellenFehler("Daten sind seit über einer Stunde veraltet")
    funde: dict = {}
    for m in roh["alerts"]:
        if not isinstance(m, dict):
            raise QuellenFehler("Meldung nicht lesbar")
        if m.get("testAlert") or m.get("technicalTestAlert"):
            continue
        kennung = m.get("identifier")
        if not isinstance(kennung, str) or not kennung:
            raise QuellenFehler("Meldung ohne Kennung")
        # POA-<nummer>-<revision>
        basis, _, revision = kennung.rpartition("-")
        if not revision.isdigit() or "-" not in basis:
            basis, revision = kennung, ""
        stufe = SCHWERE.get(m.get("severity"), 2)
        entwarnung = bool(m.get("allClear"))
        if stufe < SCHWERE[cfg["alertswiss_minimum"]] and not entwarnung:
            continue
        namen = [o["name"] for o in orte.values() if betrifft(m, o, cfg["umkreis_km"])]
        if not namen:
            continue
        schluessel = f"alertswiss:{basis}"
        bisher = funde.get(schluessel)
        if bisher and int(bisher["revision"] or 0) > int(revision or 0):
            continue
        titel = klartext(m.get("title")) or klartext(m.get("event")) or "Meldung"
        teile = [f"{SCHWERE_NAME[stufe]} · {klartext(m.get('publisherName'))}".rstrip(" ·"),
                 "Betrifft: " + ", ".join(namen)]
        if text := klartext(m.get("description")):
            teile += ["", text]
        anweisungen = [klartext(a.get("text")) for a in m.get("instructions") or [] if isinstance(a, dict)]
        if any(anweisungen):
            teile += ["", "Verhalten:"] + [f"• {a}" for a in anweisungen if a]
        teile += ["", "Quelle: www.alertswiss.ch"]
        funde[schluessel] = {
            "titel": f"{'✅ Entwarnung' if entwarnung else '🚨 ' + SCHWERE_NAME[stufe]}: {titel}",
            "kurz": titel, "text": "\n".join(teile), "stufe": 0 if entwarnung else stufe,
            "prio": 3 if entwarnung else {1: 3, 2: 4, 3: 5}[stufe],
            "link": ALERTSWISS_SEITE, "revision": revision, "beginn": None, "ende": None,
        }
    return funde


QUELLEN = {"portal": ("Naturgefahrenportal", lies_portal),
           "slf": ("SLF Davos", lies_slf),
           "alertswiss": ("Alertswiss", lies_alertswiss)}


# ---------------------------------------------------------------- Abgleich

def vergleiche(alt: dict | None, neu: dict | None) -> dict | None:
    """Welche Nachricht ergibt sich aus altem und neuem Zustand einer Warnung?"""
    if neu is None:
        if alt["stufe"] == 0:  # Entwarnung wurde schon gemeldet
            return None
        return {"titel": f"✅ Nicht mehr aktiv: {alt['kurz']}", "prio": 2, "link": alt["link"],
                "text": "Die Warnung ist in der amtlichen Quelle nicht mehr aufgeführt."}
    if alt is None:
        return None if neu["stufe"] == 0 else neu
    if neu["stufe"] > alt["stufe"]:
        return {**neu, "titel": "⬆️ " + neu["titel"]}
    if neu["stufe"] < alt["stufe"]:
        return neu if neu["stufe"] == 0 else {**neu, "titel": "⬇️ " + neu["titel"], "prio": 3}
    if neu["revision"] != alt["revision"]:
        return {**neu, "titel": "Update: " + neu["titel"], "prio": max(3, neu["prio"] - 1)}
    if neu["beginn"] and alt["ende"] and neu["beginn"] >= alt["ende"]:
        if neu["beginn"] - alt["ende"] <= KULANZ:  # nahtlose Fortsetzung, z. B. nächstes Bulletin
            return {**neu, "titel": "Weiterhin: " + neu["titel"], "prio": min(3, neu["prio"])}
        return neu  # gleiche Stufe, aber ein neues Ereignis
    return None


def sende(nachricht: dict) -> None:
    text = nachricht["text"]
    while len(text.encode()) > 3500:  # ntfy macht aus >4096 Bytes sonst einen Dateianhang
        text = text[: int(len(text) * 0.9)].rstrip() + "…"
    koerper = {"topic": os.environ["NTFY_TOPIC"].strip(), "title": nachricht["titel"][:200],
               "message": text, "priority": nachricht["prio"]}
    if nachricht.get("link"):
        koerper["click"] = nachricht["link"]
    kopf = {"Content-Type": "application/json"}
    if token := os.environ.get("NTFY_TOKEN", "").strip():
        kopf["Authorization"] = f"Bearer {token}"
    server = os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh"
    try:
        http(server, json.dumps(koerper).encode(), kopf)
    except OSError as e:
        raise SendeFehler(f"{type(e).__name__}: {e}") from e


def pruefe(orte: dict, cfg: dict, stand: dict, jetzt: float, senden=sende, quellen=None) -> bool:
    """Eine komplette Prüfung; ändert `stand`. Rückgabe: wurde alles zugestellt?"""
    zugestellt = True
    aktiv = stand.setdefault("aktiv", {})
    fehler = stand.setdefault("fehler", {})

    def melde(nachricht: dict) -> bool:
        nonlocal zugestellt
        try:
            senden(nachricht)
            return True
        except SendeFehler as e:
            print(f"FEHLER beim Senden: {e}")
            zugestellt = False
            return False

    gebiet = ", ".join(o["name"] for o in orte.values())
    if stand.get("gebiet") != sorted(orte):
        # Neue Ortsliste: Einträge entfernter Orte still vergessen
        for s in [s for s in aktiv if s.startswith(("portal:", "slf:")) and s.split(":")[1] not in orte]:
            del aktiv[s]
        if melde({"titel": "Naturgefahren-Warner ist aktiv", "prio": 3, "link": PORTAL,
                  "text": f"Überwacht: {gebiet}"}):
            stand["gebiet"], stand["lebenszeichen"] = sorted(orte), jetzt

    for kuerzel, (name, lies) in (quellen or QUELLEN).items():
        try:
            funde = lies(orte, cfg, jetzt)
        except Exception as e:  # Eine defekte Quelle darf die andere nie blockieren
            print(f"{name}: FEHLER {type(e).__name__}: {e}")
            f = fehler.setdefault(kuerzel, {"seit": jetzt, "gemeldet": False})
            if not f["gemeldet"] and jetzt - f["seit"] >= cfg["stoerung_nach_minuten"] * 60:
                f["gemeldet"] = melde({
                    "titel": f"⚠️ Warner gestört: {name}", "prio": 4, "link": PORTAL,
                    "text": f"{name} ist seit {zeit(f['seit'])} nicht lesbar. Von dort kommen "
                            "zurzeit KEINE Warnungen. Bitte selbst nachsehen: naturgefahren.ch, alert.swiss"})
            continue
        print(f"{name}: ok, {len(funde)} aktive Meldung(en) für das Gebiet")
        if fehler.get(kuerzel, {}).get("gemeldet"):
            if melde({"titel": f"✅ {name} wieder verfügbar", "prio": 2, "link": PORTAL,
                      "text": "Die Überwachung läuft wieder normal."}):
                del fehler[kuerzel]
        else:
            fehler.pop(kuerzel, None)

        alte = {s for s in aktiv if s.startswith(kuerzel + ":")}
        # Dringendstes zuerst
        for s in sorted(alte | set(funde), key=lambda s: -funde.get(s, {"prio": 0})["prio"]):
            neu = funde.get(s)
            ende = aktiv.get(s, {}).get("ende")
            if neu is None and ende and ende <= jetzt < ende + KULANZ:
                continue  # regulär abgelaufen: kurz auf eine Folgewarnung warten
            nachricht = vergleiche(aktiv.get(s), neu)
            if nachricht and not melde(nachricht):
                continue  # Stand bleibt alt -> nächster Lauf versucht es erneut
            if neu is None:
                del aktiv[s]
            else:
                aktiv[s] = {k: neu[k] for k in ("stufe", "revision", "beginn", "ende", "kurz", "link")}

    tage = cfg["lebenszeichen_tage"]
    if tage and jetzt - stand.get("lebenszeichen", jetzt) >= tage * 86400 and not fehler:
        if melde({"titel": "Naturgefahren-Warner läuft", "prio": 2, "link": PORTAL,
                  "text": f"Alles in Ordnung. Überwacht: {gebiet}. Aktive Warnungen: {len(aktiv)}"}):
            stand["lebenszeichen"] = jetzt
    return zugestellt


# ---------------------------------------------------------------- Start

def lade_orte(plz_text: str) -> dict:
    alle = json.loads((HIER / "daten/orte.json").read_text("utf-8"))["orte"]
    liste = list(dict.fromkeys(re.findall(r"[^\s,;]+", plz_text)))
    if not liste:
        sys.exit("Keine Postleitzahl angegeben (Secret/Variable PLZ, z. B. 8001,3920).")
    falsch = [i for i, p in enumerate(liste, 1) if p not in alle]
    if falsch:
        sys.exit(f"Unbekannte Postleitzahl an Position {falsch} der Liste PLZ.")
    return {p: alle[p] for p in liste}


def lade_config() -> dict:
    cfg = tomllib.loads((HIER / "config.toml").read_text("utf-8"))
    if cfg["alertswiss_minimum"] not in SCHWERE:
        sys.exit("config.toml: alertswiss_minimum muss minor, moderate oder severe sein.")
    if unbekannt := set(cfg["mindeststufe"]) - set(GEFAHREN) - {"standard"}:
        sys.exit(f"config.toml: unbekannte Gefahr {sorted(unbekannt)}")
    return cfg


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--stand", type=Path, default=HIER / "stand/stand.json")
    p.add_argument("--test", action="store_true", help="nur eine Testnachricht senden")
    p.add_argument("--trocken", action="store_true", help="Nachrichten anzeigen statt senden, Stand nicht speichern")
    a = p.parse_args()
    if not a.trocken and not os.environ.get("NTFY_TOPIC", "").strip():
        sys.exit("NTFY_TOPIC fehlt.")
    if a.test:
        sende({"titel": "🔔 Testwarnung", "prio": 5, "link": PORTAL,
               "text": "Nur ein Test. So laut klingt eine Warnung der höchsten Stufe."})
        print("Testnachricht gesendet.")
        return 0
    orte, cfg = lade_orte(os.environ.get("PLZ", "")), lade_config()
    try:
        stand = json.loads(a.stand.read_text("utf-8"))
    except (OSError, ValueError):
        stand = {}
    if a.trocken:
        pruefe(orte, cfg, stand, time.time(),
               lambda n: print(f"\n[Priorität {n['prio']}] {n['titel']}\n{n['text']}\n"))
        return 0
    vorher = json.dumps(stand, sort_keys=True)
    ok = pruefe(orte, cfg, stand, time.time())
    geaendert = json.dumps(stand, sort_keys=True) != vorher
    if geaendert:
        a.stand.parent.mkdir(parents=True, exist_ok=True)
        temp = a.stand.with_suffix(".tmp")
        temp.write_text(json.dumps(stand, ensure_ascii=False, indent=1), "utf-8")
        temp.replace(a.stand)
    if pfad := os.environ.get("GITHUB_OUTPUT"):
        with open(pfad, "a", encoding="utf-8") as f:
            f.write(f"geaendert={'ja' if geaendert else 'nein'}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
