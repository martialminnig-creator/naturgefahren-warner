import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import warner as w

T = 1_800_000_000
CFG = w.lade_config()
ZH = w.lade_orte("8001")


def gefahr(stufe=3, **k):
    return {"warnlevel": stufe, "areas": [143], "onset": T - 60, "expires": T + 3600,
            "description": "<b>Sturm</b><br/>B&ouml;en bis 110 km/h", **k}


def portal(art="wind", *eintraege):
    return w.werte_portal_aus({"hazards": {art: list(eintraege)}}, ZH, CFG, T)


def meldung(kennung="POA-1-1", **k):
    return {"identifier": kennung, "title": {"title": "Hochwasser"}, "severity": "moderate",
            "publisherName": "Kanton Zürich", "instructions": [{"text": "Keller meiden"}],
            "areas": [{"polygons": [{"coordinates": [["47.3", "8.4"], ["47.3", "8.7"], ["47.5", "8.7"], ["47.5", "8.4"]]}],
                       "circles": [], "regions": [{"region": "ZH"}]}], **k}


def alarm(*m, orte=ZH, **k):
    return w.werte_alertswiss_aus({"alerts": list(m), **k}, orte, CFG)


class Portal(unittest.TestCase):
    def test_treffer(self):
        (m,) = portal("wind", gefahr()).values()
        self.assertIn("Wind Stufe 3 – Zürich", m["titel"])
        self.assertIn("Sturm\nBöen bis 110 km/h", m["text"])
        self.assertEqual(m["prio"], 4)

    def test_gefiltert(self):
        self.assertTrue(portal("wind", gefahr(2)))
        self.assertFalse(portal("snow", gefahr(2), gefahr(areas=[1]), gefahr(expires=T - 1)))
        self.assertTrue(portal("earthquake", gefahr(2)))

    def test_regionensystem_und_hoechste_stufe(self):
        self.assertFalse(portal("forestfire", gefahr()))
        self.assertTrue(portal("forestfire", gefahr(areas=[2600])))
        (m,) = portal("wind", gefahr(3), gefahr(5), gefahr(4)).values()
        self.assertEqual((m["stufe"], m["prio"]), (5, 5))

    def test_formatwechsel_ist_fehler(self):
        for roh in ({}, {"hazards": []}, {"hazards": {}}, {"hazards": {"wind": [gefahr("x")]}}, {"hazards": {"wind": [{}]}}):
            with self.assertRaises(w.QuellenFehler):
                w.werte_portal_aus(roh, ZH, CFG, T)


def bulletin(stufe="considerable", region="CH-9311", von="2027-01-15T07:00:00Z", bis="2027-01-15T16:00:00Z"):
    return {"regions": [{"regionID": region}], "validTime": {"startTime": von, "endTime": bis},
            "dangerRatings": [{"mainValue": "low"}, {"mainValue": stufe}],
            "avalancheProblems": [{"comment": "Triebschnee.", "customData": {"CH": {"coreZoneText": "über 2000m"}}}]}


def slf(*b):
    return w.werte_slf_aus({"bulletins": list(b)}, ZH, CFG, T)  # T = 15.01.2027 08:00 UTC


class Slf(unittest.TestCase):
    def test_bulletin(self):
        (m,) = slf(bulletin()).values()
        self.assertEqual((m["stufe"], m["prio"]), (3, 4))
        self.assertIn("Prognose 15.01. 08:00 bis 15.01. 17:00\n\nüber 2000m\nTriebschnee.", m["text"])
        self.assertFalse(slf(bulletin("moderate"), bulletin(region="CH-1111"), bulletin("no_rating")))
        self.assertFalse(slf())  # Sommer
        self.assertFalse(slf(bulletin(bis="2027-01-15T07:30:00Z")))

    def test_formatwechsel_ist_fehler(self):
        for roh in ({}, {"bulletins": [{}]}, {"bulletins": [bulletin("neu")]}):
            with self.assertRaises(w.QuellenFehler):
                w.werte_slf_aus(roh, ZH, CFG, T)


class Alertswiss(unittest.TestCase):
    def test_gebiet(self):
        self.assertTrue(alarm(meldung()))
        self.assertFalse(alarm(meldung(), orte=w.lade_orte("3920")))
        self.assertTrue(alarm(meldung(nationWide=True), orte=w.lade_orte("3920")))
        nur_kanton = [{"polygons": [], "circles": [], "regions": [{"region": "VS"}]}]
        self.assertTrue(alarm(meldung(areas=nur_kanton), orte=w.lade_orte("3920")))
        self.assertFalse(alarm(meldung(areas=nur_kanton)))

    def test_umkreis(self):
        def kreis(lat):
            return [{"circles": [{"centerPosition": [str(lat), "8.0"], "radius": "1"}], "regions": []}]
        ort = {"x": {"name": "X", "punkte": [[47.0, 8.0]], "kantone": ["LU"]}}
        self.assertTrue(alarm(meldung(areas=kreis(47.03)), orte=ort))   # 3.3 km
        self.assertFalse(alarm(meldung(areas=kreis(47.05)), orte=ort))  # 5.5 km

    def test_filter_und_revision(self):
        self.assertFalse(alarm(meldung(technicalTestAlert=True), meldung(severity="minor")))
        (m,) = alarm(meldung("POA-1-2"), meldung("POA-1-10"), meldung("POA-1-9")).values()
        self.assertEqual(m["revision"], "10")

    def test_veraltet(self):
        with self.assertRaises(w.QuellenFehler):
            alarm(heartbeatAgeInMillis=7_200_000)


class Ablauf(unittest.TestCase):
    def setUp(self):
        self.stand, self.post, self.p, self.a = {}, [], {}, {}
        self.kaputt = False

    def lauf(self, t=T):
        def lies(name):
            def f(*_):
                if isinstance(getattr(self, name), Exception):
                    raise getattr(self, name)
                return getattr(self, name)
            return f

        def senden(n):
            if self.kaputt:
                raise w.SendeFehler("weg")
            self.post.append(n)
        self.post.clear()
        # über JSON, wie zwischen zwei echten Läufen
        self.stand = json.loads(json.dumps(self.stand))
        ok = w.pruefe(ZH, CFG, self.stand, t, senden, {"portal": ("P", lies("p")), "alertswiss": ("A", lies("a"))})
        self.assertEqual(ok, not self.kaputt)
        return [n["titel"] for n in self.post]

    def test_lebenslauf(self):
        self.p = portal("wind", gefahr(3))
        self.assertEqual(len(self.lauf()), 2)  # Startmeldung + Warnung
        self.assertEqual(self.lauf(), [])      # keine Wiederholung
        self.p = portal("wind", gefahr(4))
        self.assertTrue(self.lauf()[0].startswith("⬆️"))
        self.p = portal("wind", gefahr(3))
        self.assertTrue(self.lauf()[0].startswith("⬇️"))
        self.p = portal("wind", gefahr(3, onset=T + 7200, expires=T + 9999))
        self.assertEqual(len(self.lauf()), 1)  # neues Ereignis gleicher Stufe
        self.p = {}
        self.assertIn("Nicht mehr aktiv", self.lauf()[0])
        self.assertEqual(self.lauf(), [])

    def test_folgewarnung_und_ablauf(self):
        self.p = portal("wind", gefahr())  # endet T+3600
        self.lauf()
        self.p = {}
        self.assertEqual(self.lauf(T + 3700), [])  # Lücke zwischen zwei Bulletins
        self.p = portal("wind", gefahr(onset=T + 3600, expires=T + 90000))
        self.assertTrue(self.lauf(T + 4200)[0].startswith("Weiterhin"))
        self.assertEqual(self.lauf(T + 4800), [])
        self.p = {}
        self.assertEqual(self.lauf(T + 90100), [])
        self.assertIn("Nicht mehr aktiv", self.lauf(T + 90000 + 7200)[0])

    def test_vorhersage_kommt_vorab(self):
        self.p = portal("wind", gefahr(is_outlook=True, onset=T + 86400, expires=T + 2 * 86400))
        self.assertTrue(any("Vorwarnung Wind" in t for t in self.lauf()))
        self.assertIn("Ab ", self.post[1]["text"])

    def test_alertswiss_entwarnung(self):
        self.a = alarm(meldung("POA-1-1"))
        self.lauf()
        self.a = alarm(meldung("POA-1-2"))
        self.assertTrue(self.lauf()[0].startswith("Update"))
        self.a = alarm(meldung("POA-1-3", allClear=True, severity="minor"))
        self.assertIn("Entwarnung", self.lauf()[0])
        self.a = {}
        self.assertEqual(self.lauf(), [])

    def test_sendefehler_wird_nachgeholt(self):
        self.lauf()
        self.p, self.kaputt = portal("wind", gefahr()), True
        self.lauf()
        self.kaputt = False
        self.assertEqual(len(self.lauf()), 1)

    def test_quellenausfall(self):
        self.p = portal("wind", gefahr())
        self.lauf()
        self.p, self.a = w.QuellenFehler("weg"), alarm(meldung())
        self.assertEqual(len(self.lauf()), 1)  # andere Quelle warnt trotzdem, kein "nicht mehr aktiv"
        self.assertIn("gestört", self.lauf(T + 3600)[0])
        self.assertEqual(self.lauf(T + 7200), [])
        self.p = portal("wind", gefahr())
        self.assertEqual(self.lauf(T + 7300), ["✅ P wieder verfügbar"])

    def test_lebenszeichen(self):
        self.lauf()
        self.assertEqual(self.lauf(T + 6 * 86400), [])
        self.assertEqual(self.lauf(T + 7 * 86400), ["Naturgefahren-Warner läuft"])


class Senden(unittest.TestCase):
    def test_echter_http_versand(self):
        empfangen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                empfangen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_):
                pass
        s = HTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        umgebung = {"NTFY_TOPIC": "geheim", "NTFY_SERVER": f"http://127.0.0.1:{s.server_port}", "no_proxy": "127.0.0.1"}
        with mock.patch.dict(os.environ, umgebung):
            w.sende({"titel": "🌊 Ü", "text": "ä" * 5000, "prio": 5, "link": "https://x.ch"})
        pfad, k = empfangen[0]
        self.assertEqual((pfad, k["topic"], k["title"], k["priority"]), ("/", "geheim", "🌊 Ü", 5))
        self.assertLess(len(k["message"].encode()), 3600)


if __name__ == "__main__":
    unittest.main()
