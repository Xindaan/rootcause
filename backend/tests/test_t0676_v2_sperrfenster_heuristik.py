"""T-0676 V2 (Entscheid Maintainer 14.12.2026): Sensor-Heuristik schweigt im
`automatik_sperrfenster` fuer Zonen am Gardena-Ventil.

Realfall: Winterpause seit 31.10.2026, Hahn zu. Bis 14.12. schrieb die
Heuristik trotzdem 21 Vermutungs-Laeufe fuer hecke (Regen/Frost-Spruenge),
dazu Watchdog-Rueckfragen. Balkon- und Wohnungszonen ohne Ventil giesst Maintainer
von Hand; dort bleibt der Detektor an.

Je Test eine Grenze: Ventil-Zone im Fenster, Zone ohne Ventil im Fenster,
Rueckblick nach Fensterende (Zeitpunkt des Sprungs entscheidet, nicht `jetzt`).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from bewaesserung.modelle import AutomatikSperrfenster, SensorMessung
from bewaesserung.sensor_backfill import SensorBackfillJob
from bewaesserung.speicher import VENTIL_ID_SENSOR_HEURISTIK, Speicher

WINTER = AutomatikSperrfenster(
    von=datetime(2026, 10, 31, 19, 0), bis=datetime(2027, 4, 1, 0, 0),
    grund="Winterpause Test", hahn_zu=True,
)
ZEITUMSTELLUNG = AutomatikSperrfenster(
    von=datetime(2026, 10, 25, 1, 30), bis=datetime(2026, 10, 25, 3, 30),
    grund="Zeitumstellung",
)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def speicher(tmp_path):
    s = Speicher(str(tmp_path / "v2.db"))
    _run(s.verbinden())
    try:
        yield s
    finally:
        _run(s.schliessen())


def _sprung(sp: Speicher, zone: str, t: datetime, von: float = 40.0, auf: float = 55.0) -> None:
    for zeit, wert in ((t, von), (t + timedelta(minutes=30), auf)):
        _run(sp.speichere_messung(SensorMessung(
            zeitstempel=zeit, zone_id=zone, boden_feuchte=wert,
            boden_temperatur=5.0, batterie_prozent=90.0,
        )))


def _job(sp: Speicher, zone: str, mit_ventil: bool, fenster=(WINTER,)) -> SensorBackfillJob:
    return SensorBackfillJob(
        sp, zone_ids=[zone],
        zone_zu_kanal={zone: 2} if mit_ventil else None,
        indoor_zone_ids=set() if mit_ventil else {zone},
        sperrfenster=list(fenster),
    )


def _heuristik(sp: Speicher, zone: str):
    return [e for e in _run(sp.hole_ventil_ereignisse(zone)) if e.ventil_id == VENTIL_ID_SENSOR_HEURISTIK]


def test_ventil_zone_im_sperrfenster_schreibt_nichts(speicher):
    t = datetime(2026, 11, 1, 7, 42)
    _sprung(speicher, "hecke", t)
    assert _run(_job(speicher, "hecke", True).aktualisiere_wenn_faellig(jetzt=t + timedelta(hours=2))) == 0
    assert _heuristik(speicher, "hecke") == []


def test_zone_ohne_ventil_im_sperrfenster_bleibt_erkannt(speicher):
    t = datetime(2026, 11, 21, 16, 37)
    _sprung(speicher, "fuchsie", t)
    assert _run(_job(speicher, "fuchsie", False).aktualisiere_wenn_faellig(jetzt=t + timedelta(hours=2))) == 1


def test_nach_fensterende_kein_nachtrag_der_wintersprunge(speicher):
    # Erster Lauf nach dem Aufdrehen: Rueckblick 7 Tage reicht ins Fenster.
    im_fenster = datetime(2027, 3, 29, 12, 0)
    danach = datetime(2027, 4, 1, 10, 0)
    _sprung(speicher, "hecke", im_fenster)
    _sprung(speicher, "hecke", danach, von=30.0, auf=45.0)
    neu = _run(_job(speicher, "hecke", True).aktualisiere_wenn_faellig(jetzt=danach + timedelta(hours=2)))
    assert neu == 1
    assert {e.zeitstempel.date() for e in _heuristik(speicher, "hecke")} == {danach.date()}


def test_sperrfenster_ohne_hahn_zu_laesst_heuristik_an(speicher):
    # Gate-Befund 1: Zeitumstellung sperrt nur die Automatik, Wasser bleibt moeglich.
    t = datetime(2026, 10, 25, 1, 45)
    _sprung(speicher, "hecke", t)
    neu = _run(_job(speicher, "hecke", True, (ZEITUMSTELLUNG, WINTER)).aktualisiere_wenn_faellig(
        jetzt=t + timedelta(hours=2)))
    assert neu == 1


def test_sprung_ueber_das_fensterende_wird_nicht_geschrieben(speicher):
    # Gate-Befund 2: Sprung beginnt im Fenster (31.03. 23:50), endet danach.
    t = datetime(2027, 3, 31, 23, 50)
    _sprung(speicher, "hecke", t)
    neu = _run(_job(speicher, "hecke", True).aktualisiere_wenn_faellig(jetzt=t + timedelta(hours=2)))
    assert neu == 0
