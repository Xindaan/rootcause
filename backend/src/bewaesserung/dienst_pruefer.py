"""T-0681 c: Pruefer AUSSERHALB des Dienstes -- meldet, wenn der Dienst
keine Entscheidungen mehr schreibt.

**Warum ausserhalb.** Start-Waechter (T-0633) und Loop-Waechter (T-0681 a)
laufen im Dienstprozess. Ist der Prozess weg, schweigen sie. Realfall 28.09.:
Prozess per SIGTERM beendet, launchd startet einen sauberen Exit nicht neu
(`KeepAlive.SuccessfulExit=false`), 18,5 h ohne Dienst und ohne Meldung.

**Ablauf.** launchd startet dieses Modul alle 15 min
(`service/de.xindaan.pflanzen-dashboard-pruefer.plist`). Es liest nur:
juengste Zeile in `entscheidung_log` (die Schleife schreibt alle 5 min
Zeilen, auch im Sperrfenster), dazu Aufwach- und Bootzeit per `sysctl`.
Kein Schreiben in die DB, keine Ventil- oder Geraete-Aufrufe.

**Laptop-Schlaf.** Das Alter des letzten Eintrags zaehlt auf der Wanduhr,
also inklusive Schlaf. Darum schweigt der Pruefer `KARENZ` lang nach dem
Aufwachen und nach dem Boot; in der Zeit holt die Schleife ihren Zyklus nach.

Zustand (Drossel, offener Alarm) in `daten/dienst_pruefer_status.json`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

#: Kein Eintrag seit so langer Zeit = Dienst steht (6 verpasste Zyklen).
FRIST = timedelta(minutes=30)
#: Nach Aufwachen/Boot so lange still (Nachholen der Schleife).
KARENZ = timedelta(minutes=30)
#: Hoechstens ein Alarm je so viel Zeit, solange der Ausfall anhaelt.
DROSSEL = timedelta(hours=6)

PROJEKT_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Lage:
    jetzt: datetime
    letzter_eintrag: datetime | None
    wach_seit: datetime | None       # spaeteres von Boot und letztem Aufwachen
    alarm_offen: bool
    letzter_alarm: datetime | None
    steht_vorher: bool = False       # stand der Dienst schon beim letzten Lauf?


def _dauer(von: datetime, bis: datetime) -> timedelta:
    """Gate T-0681 c B3: ueber Epochen-Sekunden, damit die Zeitumstellung
    (naive Ortszeit in der DB) keine Stunde dazu- oder abzieht."""
    return timedelta(seconds=bis.timestamp() - von.timestamp())


def steht(lage: Lage) -> bool:
    return lage.letzter_eintrag is None or _dauer(lage.letzter_eintrag, lage.jetzt) > FRIST


def entscheide(lage: Lage) -> str | None:
    """'alarm', 'entwarnung' oder None. Reine Funktion, damit jede Grenze
    ohne System-Uhr testbar ist."""
    if not steht(lage):
        return "entwarnung" if lage.alarm_offen else None
    if lage.wach_seit is not None and _dauer(lage.wach_seit, lage.jetzt) < KARENZ:
        return None
    # Gate B5: erst beim zweiten Lauf in Folge (Login nach unbeaufsichtigtem
    # Boot: der Pruefer laeuft per RunAtLoad vor der ersten Dienstzeile).
    if not lage.steht_vorher:
        return None
    if lage.letzter_alarm is not None and _dauer(lage.letzter_alarm, lage.jetzt) < DROSSEL:
        return None
    return "alarm"


def text_fuer(entscheid: str, lage: Lage) -> str:
    if entscheid == "entwarnung":
        return "Gardena-Dienst: schreibt wieder Entscheidungen (Entwarnung)."
    if lage.letzter_eintrag is None:
        seit = "noch nie"
    else:
        stunden = _dauer(lage.letzter_eintrag, lage.jetzt).total_seconds() / 3600
        seit = f"seit {lage.letzter_eintrag:%d.%m. %H:%M} ({stunden:.1f} h)"
    return (
        f"Gardena-Dienst: keine Entscheidung {seit}. Dienst laeuft nicht, "
        "haengt oder startet nicht; keine Automatik. Pruefen: ./service.sh "
        "status. Absichtlich gestoppt? Pruefer aus: ./service.sh pruefer-entfernen"
    )


# ----- Lesen der Lage (nur lesend) -----------------------------------------

def _sysctl_zeit(name: str) -> datetime | None:
    try:
        roh = subprocess.run(
            ["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True,
            timeout=5, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"sec = (\d+)", roh)
    return datetime.fromtimestamp(int(m.group(1))) if m else None


def wach_seit() -> datetime | None:
    zeiten = [z for z in (_sysctl_zeit("kern.boottime"), _sysctl_zeit("kern.waketime")) if z]
    return max(zeiten) if zeiten else None


def letzter_eintrag(db_pfad: Path) -> datetime | None:
    con = sqlite3.connect(f"file:{db_pfad}?mode=ro", uri=True, timeout=10)
    try:
        zeile = con.execute("SELECT max(zeitstempel) FROM entscheidung_log").fetchone()
    finally:
        con.close()
    if not zeile or not zeile[0]:
        return None
    ts = datetime.fromisoformat(zeile[0])
    return ts.replace(tzinfo=None) if ts.tzinfo else ts


def lies_status(pfad: Path) -> dict:
    """Kaputte oder fremdartige Datei = leerer Zustand (Gate B1: vorher
    stuerzte jeder Lauf an `[]` oder einem falschen Datum ab)."""
    try:
        roh = json.loads(pfad.read_text())
    except (OSError, ValueError):
        return {}
    return roh if isinstance(roh, dict) else {}


def _zeit(wert) -> datetime | None:
    try:
        return datetime.fromisoformat(wert) if isinstance(wert, str) else None
    except ValueError:
        return None


def schreibe_status(pfad: Path, status: dict) -> None:
    tmp = pfad.with_suffix(".tmp")
    tmp.write_text(json.dumps(status))
    tmp.replace(pfad)


# ----- Ablauf ----------------------------------------------------------------

async def pruefe(
    *, db_pfad: Path, status_pfad: Path, sende, jetzt: datetime | None = None,
    wach: datetime | None = None,
) -> str | None:
    """Ein Durchlauf. `sende(text) -> bool` (async). Gibt den Entscheid zurueck."""
    jetzt = jetzt or datetime.now()
    status = lies_status(status_pfad)
    lage = Lage(
        jetzt=jetzt,
        letzter_eintrag=letzter_eintrag(db_pfad),
        wach_seit=wach,
        alarm_offen=bool(status.get("alarm_offen")),
        letzter_alarm=_zeit(status.get("letzter_alarm")),
        steht_vorher=bool(status.get("steht")),
    )
    entscheid = entscheide(lage)
    status["steht"] = steht(lage)
    if entscheid is not None and await sende(text_fuer(entscheid, lage)):
        if entscheid == "alarm":
            status.update(alarm_offen=True, letzter_alarm=jetzt.isoformat())
        else:
            # Gate B2: Entwarnung schliesst den Ausfall; ein neuer Ausfall
            # meldet sich ohne Rest-Drossel.
            status.update(alarm_offen=False, letzter_alarm=None)
    else:
        entscheid = None
    schreibe_status(status_pfad, status)
    return entscheid


async def melde_eigenen_fehler(
    *, fehler: BaseException, status_pfad: Path, sende, jetzt: datetime | None = None,
) -> bool:
    """Gate B1: der Pruefer selbst scheitert (kaputte Config, DB weg). Er
    darf nicht still sterben -- oft ist es dieselbe Ursache, an der der
    Dienst haengt. Gedrosselt wie der Alarm."""
    jetzt = jetzt or datetime.now()
    status = lies_status(status_pfad)
    zuletzt = _zeit(status.get("letzter_fehler"))
    if zuletzt is not None and _dauer(zuletzt, jetzt) < DROSSEL:
        return False
    text = (
        "Gardena-Dienstpruefer kann nicht pruefen: "
        f"{type(fehler).__name__}: {str(fehler)[:120]}. Vermutlich steht auch "
        "der Dienst (Config/DB). Pruefen: ./service.sh status"
    )
    if not await sende(text):
        return False
    status["letzter_fehler"] = jetzt.isoformat()
    try:
        schreibe_status(status_pfad, status)
    except OSError:
        pass
    return True


def main() -> int:
    import dotenv

    from bewaesserung.benachrichtigung import Benachrichtiger

    dotenv.load_dotenv(PROJEKT_ROOT / ".env")
    trocken = "--trocken" in sys.argv
    status_pfad = PROJEKT_ROOT / "daten" / "dienst_pruefer_status.json"
    benachrichtiger = Benachrichtiger()
    # Fallback ohne Config (Gate B1): Empfaenger aus .env, DB am Standardort.
    empfaenger = os.environ.get("IMESSAGE_EMPFAENGER", "")
    db_pfad = PROJEKT_ROOT / "backend" / "daten" / "bewaesserung.db"

    async def sende(text: str) -> bool:
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} dienst_pruefer: {text}", flush=True)
        if trocken or not empfaenger:
            return False
        return await benachrichtiger.sende_text(empfaenger, text)

    if "--test" in sys.argv:
        # Abnahme nach der Installation (Gate B6): beweist den Versandweg aus
        # genau diesem launchd-Kontext bzw. Programm.
        ok = asyncio.run(sende("Gardena-Dienstpruefer: Testnachricht, Versand geht."))
        return 0 if ok else 1

    try:
        from bewaesserung.konfig import lade_konfig

        konfig = lade_konfig(PROJEKT_ROOT / "config" / "default.yaml")
        if not konfig.watchdog.aktiv:
            return 0
        empfaenger = konfig.watchdog.empfaenger or empfaenger
        db_pfad = (PROJEKT_ROOT / "backend" / konfig.speicher.db_pfad).resolve()
        entscheid = asyncio.run(pruefe(
            db_pfad=db_pfad, status_pfad=status_pfad, sende=sende, wach=wach_seit(),
        ))
    except Exception as fehler:  # noqa: BLE001 -- bewusst alles, siehe Docstring
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S} dienst_pruefer: FEHLER {fehler!r}", flush=True)
        asyncio.run(melde_eigenen_fehler(fehler=fehler, status_pfad=status_pfad, sende=sende))
        return 1
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} dienst_pruefer: entscheid={entscheid}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
