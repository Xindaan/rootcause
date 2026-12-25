"""T-0679: Ausschlussfenster der Sensor-Heuristik gelten am Zeitpunkt des
Sprungs, nicht am Zeitpunkt des Scans.

Der Scan liest ab dem letzten Heuristik-Anker ohne Obergrenze zurueck. Endet
ein `ml_ausschluss_fenster` oder ein Wartungsfenster, trug der naechste Lauf
die Spruenge aus dem Fenster nachtraeglich als Vermutungen ein (Isomorphie-
Fund zu T-0676 V2). Je Fensterquelle ein Test; dazu die Kontrolle, dass ein
Sprung nach dem Fenster weiter geschrieben wird.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from bewaesserung.modelle import SensorMessung
from bewaesserung.sensor_backfill import SensorBackfillJob
from bewaesserung.speicher import VENTIL_ID_SENSOR_HEURISTIK, Speicher

ZONE = "waldblumenhain"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def speicher(tmp_path):
    s = Speicher(str(tmp_path / "t0679.db"))
    _run(s.verbinden())
    try:
        yield s
    finally:
        _run(s.schliessen())


def _sprung(sp: Speicher, t: datetime, von: float = 40.0, auf: float = 55.0) -> None:
    for zeit, wert in ((t, von), (t + timedelta(minutes=30), auf)):
        _run(sp.speichere_messung(SensorMessung(
            zeitstempel=zeit, zone_id=ZONE, boden_feuchte=wert,
            boden_temperatur=15.0, batterie_prozent=90.0,
        )))


def _heuristik_tage(sp: Speicher):
    return {e.zeitstempel.date() for e in _run(sp.hole_ventil_ereignisse(ZONE))
            if e.ventil_id == VENTIL_ID_SENSOR_HEURISTIK}


def test_statisches_fenster_vorbei_kein_nachtrag(speicher):
    im_fenster, danach = datetime(2026, 6, 3, 12, 0), datetime(2026, 6, 6, 12, 0)
    _sprung(speicher, im_fenster)
    _sprung(speicher, danach, von=30.0, auf=45.0)
    job = SensorBackfillJob(
        speicher, zone_ids=[ZONE], indoor_zone_ids={ZONE},
        ausschluss_fenster_pro_zone={ZONE: [(datetime(2026, 6, 1), datetime(2026, 6, 5), None)]},
    )
    assert _run(job.aktualisiere_wenn_faellig(jetzt=danach + timedelta(hours=2))) == 1
    assert _heuristik_tage(speicher) == {danach.date()}


def test_geschlossenes_wartungsfenster_kein_nachtrag(speicher):
    im_fenster, danach = datetime(2026, 6, 3, 12, 0), datetime(2026, 6, 6, 12, 0)
    fid = _run(speicher.starte_wartungs_fenster(ZONE, grund="Einschlaemmen", jetzt=datetime(2026, 6, 3, 11, 0)))
    _run(speicher.beende_wartungs_fenster(fid, jetzt=datetime(2026, 6, 4, 11, 0)))
    _sprung(speicher, im_fenster)
    _sprung(speicher, danach, von=30.0, auf=45.0)
    job = SensorBackfillJob(speicher, zone_ids=[ZONE], indoor_zone_ids={ZONE})
    assert _run(job.aktualisiere_wenn_faellig(jetzt=danach + timedelta(hours=2))) == 1
    assert _heuristik_tage(speicher) == {danach.date()}
