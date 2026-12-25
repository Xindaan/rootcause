"""T-0681 c: Pruefer ausserhalb des Dienstes. Echte SQLite-Datei mit
`entscheidung_log`, feste Uhr und Aufwachzeit, Sende-Attrappe."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta

import pytest

from bewaesserung import dienst_pruefer as dp

JETZT = datetime(2027, 6, 15, 12, 0)
LANGE_WACH = JETZT - timedelta(days=1)


@pytest.fixture
def pfade(tmp_path):
    db = tmp_path / "b.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE entscheidung_log (zeitstempel TEXT)")
    con.commit()
    con.close()
    return db, tmp_path / "status.json"


def _eintrag(db, zeit):
    con = sqlite3.connect(db)
    con.execute("INSERT INTO entscheidung_log VALUES (?)", (zeit.isoformat(),))
    con.commit()
    con.close()


class _Sender:
    def __init__(self, erfolg=True):
        self.texte, self.erfolg = [], erfolg

    async def __call__(self, text):
        self.texte.append(text)
        return self.erfolg


def _lauf(pfade, sender, jetzt=JETZT, wach=LANGE_WACH):
    db, status = pfade
    return asyncio.run(dp.pruefe(db_pfad=db, status_pfad=status, sende=sender,
                                 jetzt=jetzt, wach=wach))


def _zwei(pfade, sender, jetzt=JETZT, wach=LANGE_WACH):
    """Vorlauf 15 min frueher (der Alarm braucht zwei 'steht'-Laeufe)."""
    _lauf(pfade, sender, jetzt - timedelta(minutes=15), wach)
    return _lauf(pfade, sender, jetzt, wach)


def test_frischer_eintrag_kein_alarm(pfade):
    _eintrag(pfade[0], JETZT - timedelta(minutes=29))
    s = _Sender()
    assert _lauf(pfade, s) is None and s.texte == []


def test_eintrag_aelter_als_30_min_alarm(pfade):
    _eintrag(pfade[0], JETZT - timedelta(minutes=50))
    s = _Sender()
    assert _zwei(pfade, s) == "alarm"
    assert "keine Entscheidung seit 15.06. 11:10" in s.texte[0]


def test_leere_tabelle_alarm(pfade):
    s = _Sender()
    assert _zwei(pfade, s) == "alarm"
    assert "noch nie" in s.texte[0]


def test_karenz_nach_aufwachen(pfade):
    _eintrag(pfade[0], JETZT - timedelta(hours=8))      # Nacht im Schlaf
    s = _Sender()
    assert _zwei(pfade, s, wach=JETZT - timedelta(minutes=29)) is None
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(minutes=2),
                 wach=JETZT - timedelta(minutes=29)) == "alarm"


def test_drossel_6h_und_entwarnung(pfade):
    db, _ = pfade
    _eintrag(db, JETZT - timedelta(hours=1))
    s = _Sender()
    assert _zwei(pfade, s) == "alarm"
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(hours=5)) is None
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(hours=6, minutes=1)) == "alarm"
    _eintrag(db, JETZT + timedelta(hours=6, minutes=10))
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(hours=6, minutes=15)) == "entwarnung"
    assert "Entwarnung" in s.texte[-1]
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(hours=6, minutes=20)) is None
    # Gate B2: ein neuer Ausfall nach der Entwarnung meldet sich ohne Rest-Drossel.
    assert _zwei(pfade, s, jetzt=JETZT + timedelta(hours=7, minutes=30)) == "alarm"


def test_gescheiterter_versand_wird_wiederholt(pfade):
    _eintrag(pfade[0], JETZT - timedelta(hours=1))
    s = _Sender(erfolg=False)
    assert _zwei(pfade, s) is None
    s.erfolg = True
    assert _lauf(pfade, s, jetzt=JETZT + timedelta(minutes=15)) == "alarm"


def test_ohne_offenen_alarm_keine_entwarnung(pfade):
    _eintrag(pfade[0], JETZT - timedelta(minutes=5))
    s = _Sender()
    assert _lauf(pfade, s) is None and s.texte == []


def test_db_nur_lesend(pfade, tmp_path):
    """Der Pruefer oeffnet die DB mit mode=ro: Schreiben scheitert."""
    db, _ = pfade
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("INSERT INTO entscheidung_log VALUES ('x')")
    con.close()
    assert "mode=ro" in __import__("inspect").getsource(dp.letzter_eintrag)


def test_wach_seit_liest_sysctl():
    w = dp.wach_seit()
    assert w is not None and w <= datetime.now()


def test_plist_startet_genau_dieses_modul_alle_15_min():
    import plistlib
    from pathlib import Path

    plist = Path(dp.__file__).resolve().parents[3] / "service" / (
        "de.xindaan.pflanzen-dashboard-pruefer.plist")
    daten = plistlib.loads(plist.read_bytes())
    assert daten["ProgramArguments"][-2:] == ["-m", dp.__name__]
    assert daten["StartInterval"] == 900
    assert "/ABSOLUTER/PFAD/ZU/Gardena" in daten["WorkingDirectory"]   # kein echter Pfad im Repo



def test_erster_steht_lauf_alarmiert_nicht(pfade):
    """Gate B5: Login nach unbeaufsichtigtem Boot -- ein einzelner Lauf vor
    der ersten Dienstzeile ist kein Ausfall."""
    _eintrag(pfade[0], JETZT - timedelta(hours=8))
    s = _Sender()
    assert _lauf(pfade, s) is None and s.texte == []


def test_zeitumstellung_fruehjahr_kein_fehlalarm():
    """Gate B3: 01:58 CET bis 03:02 CEST sind 4 min, nicht 64."""
    import os
    import time
    alt = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    try:
        lage = dp.Lage(
            jetzt=datetime(2027, 3, 28, 3, 2), letzter_eintrag=datetime(2027, 3, 28, 1, 58),
            wach_seit=None, alarm_offen=False, letzter_alarm=None, steht_vorher=True,
        )
        assert not dp.steht(lage) and dp.entscheide(lage) is None
    finally:
        if alt is None:
            os.environ.pop("TZ")
        else:
            os.environ["TZ"] = alt
        time.tzset()


@pytest.mark.parametrize("inhalt", ["[]", "null", "1", '{"letzter_alarm": "kaputt"}'])
def test_kaputte_statusdatei_bricht_nicht(pfade, inhalt):
    db, status = pfade
    status.write_text(inhalt)
    _eintrag(db, JETZT - timedelta(hours=1))
    s = _Sender()
    assert _zwei(pfade, s) == "alarm"


def test_eigener_fehler_wird_gemeldet_und_gedrosselt(tmp_path):
    """Gate B1: der Pruefer stirbt nicht still."""
    status = tmp_path / "s.json"
    s = _Sender()
    fehler = ValueError("config kaputt")
    assert asyncio.run(dp.melde_eigenen_fehler(fehler=fehler, status_pfad=status, sende=s, jetzt=JETZT))
    assert "kann nicht pruefen: ValueError: config kaputt" in s.texte[0]
    assert not asyncio.run(dp.melde_eigenen_fehler(
        fehler=fehler, status_pfad=status, sende=s, jetzt=JETZT + timedelta(hours=1)))
    assert asyncio.run(dp.melde_eigenen_fehler(
        fehler=fehler, status_pfad=status, sende=s, jetzt=JETZT + timedelta(hours=6, minutes=1)))


def test_main_meldet_kaputte_config(monkeypatch, tmp_path):
    """Gate B1 End-to-End: main() mit kaputter Config sendet die Fehlermeldung."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "default.yaml").write_text("watchdog: [kaputt\n")
    (tmp_path / "daten").mkdir()
    monkeypatch.setattr(dp, "PROJEKT_ROOT", tmp_path)
    monkeypatch.setenv("IMESSAGE_EMPFAENGER", "x@example.invalid")
    monkeypatch.setattr("sys.argv", ["dienst_pruefer"])
    gesendet = []

    async def _sende_text(self, empfaenger, text):
        gesendet.append(text)
        return True

    monkeypatch.setattr("bewaesserung.benachrichtigung.Benachrichtiger.sende_text", _sende_text)
    assert dp.main() == 1
    assert gesendet and "kann nicht pruefen" in gesendet[0]
