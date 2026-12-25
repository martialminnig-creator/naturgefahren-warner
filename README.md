# Naturgefahren-Warner Schweiz

Prüft etwa stündlich amtliche Schweizer Quellen und schickt Warnungen als Push aufs Handy ([ntfy](https://ntfy.sh)).

> **Nur als Ergänzung verwenden.** GitHub kann Läufe verspäten oder auslassen, und die Schnittstellen sind
> teils nicht offiziell dokumentiert. Installiere zusätzlich die Apps **Alertswiss** und **MeteoSchweiz**;
> für Touren gilt immer das aktuelle Bulletin (White Risk / slf.ch).

## Was gemeldet wird

| Quelle | Inhalt | Schwelle |
|---|---|---|
| SLF Davos | Lawinenbulletin mit Schnee- und Windprognose | ab Stufe 3 (erheblich) |
| naturgefahren.ch (MeteoSchweiz, BAFU, SED) | Wind | ab Stufe 2 |
| | Schnee, Regen, Gewitter, Glätte, Hitze, Frost, Hochwasser, Waldbrand, Trockenheit | ab Stufe 3 |
| | Erdbeben | ab Stufe 2 |
| Alertswiss (BABS, Kantone) | behördliche Warnungen und Alarme | ab „Warnung“ |

Warnungen kommen, sobald sie veröffentlicht sind, also auch vor dem Ereignis; dazu Vorwarnungen (Ausblick).
Es folgen Nachrichten bei Hoch-/Rückstufung, Fortsetzung und Ende. Fällt eine Quelle 60 Minuten aus, wirst du
informiert. Einmal pro Woche kommt ein leises Lebenszeichen. Schwellen ändern: `config.toml`.

## Einrichten

1. **Handy:** App *ntfy* installieren und ein Topic mit langem Zufallsnamen abonnieren.
   Der Name wirkt wie ein Passwort: Wer ihn kennt, kann mitlesen. Vorschlag erzeugen:
   `python3 -c "import secrets; print('warn-' + secrets.token_urlsafe(16))"`
2. **GitHub:** Diesen Ordner in ein Repository legen (Standard-Branch).
3. **Secrets:** *Settings → Secrets and variables → Actions → New repository secret*
   - `PLZ`: z. B. `8001` (mehrere: `8001,3920`)
   - `NTFY_TOPIC`: das Topic aus Schritt 1
   - optional `NTFY_SERVER`, `NTFY_TOKEN` für einen eigenen ntfy-Server
4. **Testen:** *Actions → Naturgefahren prüfen → Run workflow*, Häkchen bei „Testnachricht“.
   Danach einmal ohne Häkchen starten: Es kommt „Naturgefahren-Warner ist aktiv“.
5. In der ntfy-App erlauben, dass Nachrichten hoher Priorität „Nicht stören“ übergehen (falls gewünscht).

### Öffentliches oder privates Repository?

Der Zeitplan steht auf 10 Minuten, GitHub startet ihn aber deutlich seltener (beobachtet: alle 35–55 Minuten).
Er bleibt bewusst so eng, damit trotz ausgelassener Läufe etwa stündlich geprüft wird.

- **Öffentlich:** Actions-Minuten sind kostenlos. PLZ und Topic bleiben in den Secrets, die Logs nennen keine Orte.
- **Privat:** Das Gratiskontingent (2000 Minuten/Monat) reicht nicht für alle 10 Minuten. In
  `.github/workflows/warnen.yml` dann `"3/30 * * * *"` eintragen.

`wachhalten.yml` macht monatlich einen leeren Commit, weil GitHub Zeitpläne in inaktiven öffentlichen Repos nach 60 Tagen abschaltet.

## Lokal ausführen

    PLZ=8001 python3 warner.py --trocken      # nur anzeigen, nichts senden
    python3 -m unittest discover -s tests     # Tests

Benötigt nur Python ab 3.11. Mit gesetztem `PLZ` und `NTFY_TOPIC` läuft der Dienst auch per Cron auf eigener Hardware.

## Daten

Regionenzuordnung in `daten/orte.json` (Stand 26.07.2026): naturgefahren.ch, übernommen aus
[ha_swiss_public_alerts](https://github.com/prusuino/ha_swiss_public_alerts) (MIT, © 2026 prusuino; Lizenz in
`daten/LICENSE-ha_swiss_public_alerts`). Koordinaten: [GeoNames](https://www.geonames.org) (CC BY 4.0).
Ändern die Ämter ihre Regionen, muss die Datei erneuert werden. Alertswiss-Inhalte: CC BY-NC-SA 2.5, Quelle www.alertswiss.ch.
