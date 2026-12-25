"""T-0241: /api/wetter und /api/wetter/{standort_id} liefern die aktiven
Frost/Hitze/Starkregen-Warnungen im Feld `aktive_ereignisse`.

Vor T-0241 waren WetterEreignisse nur im Ops-Tab via /api/ops/timeline
sichtbar. Die WetterKarte im Default-Tab Uebersicht zeigte sie nicht.
Backend erkennt + persistiert sie schon (wetter_ereignisse.py), Fix war
nur das Lifting des Felds in _wetter_antwort.

Regression-Schutz:
- Aktive Ereignisse (ende > jetzt oder ende=None) erscheinen.
- Abgelaufene Ereignisse (ende < jetzt) werden gefiltert.
- Pro (typ, standort_id) nur der juengste Eintrag (Dedup).
- Backward-Compat: leeres Array bei keinen Ereignissen.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from bewaesserung import api_server
from bewaesserung.api_server import app, konfiguriere_api
from bewaesserung.modelle import (
    GardenaKonfig,
    GesamtKonfig,
    SpeicherKonfig,
    StandortKonfig,
    WetterEreignis,
    WetterEreignisTyp,
    WetterKonfig,
    WetterStandortKonfig,
    WetterStunde,
    WetterVorhersage,
    ZonenKonfig,
)
from bewaesserung.speicher import Speicher


def _run(coro):
    return asyncio.run(coro)


def _konfig() -> GesamtKonfig:
    return GesamtKonfig(
        gardena=GardenaKonfig(client_id="t", client_secret="t"),
        zonen=[ZonenKonfig(zone_id="z", name="Z", ventil_kanal=1)],
        wetter=WetterKonfig(
            standorte=[WetterStandortKonfig(id="o", breite=52.52, laenge=13.405)],
        ),
        speicher=SpeicherKonfig(db_pfad=":memory:"),
        standorte=[
            StandortKonfig(
                standort_id="garten", name="Garten",
                wetter_standort="o", zonen=["z"],
            ),
        ],
    )


def _mock_wetter_manager() -> MagicMock:
    """WetterManager, der eine leere 24h-Vorhersage zurueckgibt."""
    jetzt = datetime.now().replace(minute=0, second=0, microsecond=0)
    stunden = [
        WetterStunde(
            zeitstempel=jetzt + timedelta(hours=i),
            temperatur=10.0, niederschlag_mm=0.0,
            niederschlag_wahrscheinlichkeit=0.0,
            wind_kmh=0.0, wind_richtung_grad=0.0, et0_mm=0.1,
        )
        for i in range(24)
    ]

    async def _hole(standort_id=None):
        return WetterVorhersage(
            abfrage_zeitstempel=datetime.now(),
            stunden=stunden,
        )

    mgr = MagicMock()
    mgr.hole_vorhersage.side_effect = _hole
    mgr.hole_client.return_value = MagicMock()
    return mgr


@pytest.fixture
def client_mit_ereignissen(tmp_path):
    speicher = Speicher(str(tmp_path / "wetter.db"))
    _run(speicher.verbinden())

    jetzt = datetime.now()

    # Aktive Frost-Warnung (heute Nacht): ende noch in Zukunft.
    _run(speicher.speichere_wetter_ereignis(WetterEreignis(
        zeitstempel=jetzt - timedelta(hours=2),
        typ=WetterEreignisTyp.FROST,
        standort_id="o",
        details="Min -2.3 C um 04:00",
        beginn=jetzt + timedelta(hours=8),
        ende=jetzt + timedelta(hours=14),
    )))
    # Abgelaufene Hitze-Warnung von gestern: ende ist Vergangenheit.
    _run(speicher.speichere_wetter_ereignis(WetterEreignis(
        zeitstempel=jetzt - timedelta(hours=20),
        typ=WetterEreignisTyp.HITZE,
        standort_id="o",
        details="Max 36 C",
        beginn=jetzt - timedelta(hours=18),
        ende=jetzt - timedelta(hours=4),
    )))
    # Zwei Starkregen-Eintraege fuer den gleichen Tag/Standort -> Dedup
    # behaelt den juengeren.
    _run(speicher.speichere_wetter_ereignis(WetterEreignis(
        zeitstempel=jetzt - timedelta(hours=6),
        typ=WetterEreignisTyp.STARKREGEN,
        standort_id="o",
        details="20 mm/3h erwartet",
        beginn=jetzt + timedelta(hours=2),
        ende=jetzt + timedelta(hours=5),
    )))
    _run(speicher.speichere_wetter_ereignis(WetterEreignis(
        zeitstempel=jetzt - timedelta(hours=1),
        typ=WetterEreignisTyp.STARKREGEN,
        standort_id="o",
        details="25 mm/3h erwartet (Update)",
        beginn=jetzt + timedelta(hours=3),
        ende=jetzt + timedelta(hours=6),
    )))

    konfiguriere_api(
        speicher, _konfig(), MagicMock(), MagicMock(),
        wetter_manager=_mock_wetter_manager(),
    )
    client = TestClient(app)
    try:
        yield client
    finally:
        client.close()
        _run(speicher.schliessen())


def test_wetter_endpoint_liefert_aktive_ereignisse(client_mit_ereignissen):
    """Frost (aktiv) muss im Response sein, Hitze (abgelaufen) nicht."""
    r = client_mit_ereignissen.get("/api/wetter/o")
    assert r.status_code == 200
    body = r.json()
    assert "aktive_ereignisse" in body
    typen = [e["typ"] for e in body["aktive_ereignisse"]]
    assert "frost" in typen
    assert "hitze" not in typen  # abgelaufen
    assert "starkregen" in typen


def test_lange_frostnacht_bleibt_bis_zum_ende_sichtbar(client_mit_ereignissen):
    """Gate B3: erkannt vor 26 h, der Frost dauert noch an."""
    jetzt = datetime.now()
    speicher = api_server._laufzeit.speicher
    for ort, ende in (("lang", jetzt + timedelta(hours=1)), ("offen", None)):
        _run(speicher.speichere_wetter_ereignis(WetterEreignis(
            zeitstempel=jetzt - timedelta(hours=26), typ=WetterEreignisTyp.FROST,
            standort_id=ort, details="Min -4.0°C um 05:00",
            beginn=jetzt - timedelta(hours=14), ende=ende,
        )))

    def _typen(ort):
        r = client_mit_ereignissen.get(f"/api/wetter/{ort}")
        return [e["typ"] for e in r.json()["aktive_ereignisse"]]
    assert _typen("lang") == ["frost"]
    assert _typen("offen") == []   # ohne Ende gilt weiter die 24-h-Grenze


def test_wetter_endpoint_dedupliziert_pro_typ_und_standort(
    client_mit_ereignissen,
):
    """Bei zwei Starkregen-Eintraegen fuer denselben Standort muss nur
    der juengere durchkommen."""
    r = client_mit_ereignissen.get("/api/wetter/o")
    starkregen = [
        e for e in r.json()["aktive_ereignisse"] if e["typ"] == "starkregen"
    ]
    assert len(starkregen) == 1
    assert starkregen[0]["details"] == "25 mm/3h erwartet (Update)"


def test_wetter_endpoint_ohne_ereignisse_leeres_array(tmp_path):
    """Backward-Compat: leeres Array statt fehlendem Feld."""
    speicher = Speicher(str(tmp_path / "leer.db"))
    _run(speicher.verbinden())
    konfiguriere_api(
        speicher, _konfig(), MagicMock(), MagicMock(),
        wetter_manager=_mock_wetter_manager(),
    )
    client = TestClient(app)
    try:
        r = client.get("/api/wetter/o")
        assert r.status_code == 200
        body = r.json()
        assert body.get("aktive_ereignisse") == []
    finally:
        client.close()
        _run(speicher.schliessen())


@pytest.mark.parametrize("fall, soll", [
    ("voll", (0.0, 0.6, 0.0)),
    ("luecke", (None, None, 0.0)),
    ("leer", (None, None, None)),
])
def test_t0654_fehlende_werte_sind_kein_trockenes_wetter(tmp_path, fall, soll):
    """0,0 mm nur, wenn alle sechs Stunden einen Wert haben."""
    mgr = _mock_wetter_manager()
    v = _run(mgr.hole_vorhersage())
    if fall == "luecke":
        v.stunden[2].niederschlag_mm = None
        v.stunden[2].et0_mm = None
    if fall == "leer":
        v.stunden.clear()

    async def _hole(standort_id=None):
        return v

    mgr.hole_vorhersage.side_effect = _hole
    speicher = Speicher(str(tmp_path / "t.db"))
    _run(speicher.verbinden())
    konfiguriere_api(
        speicher, _konfig(), MagicMock(), MagicMock(), wetter_manager=mgr,
    )
    client = TestClient(app)
    try:
        b = client.get("/api/wetter/o").json()
        ist = (b["niederschlag_6h_mm"], b["et0_6h_mm"], b["wind_6h_kmh"])
        assert ist == pytest.approx(soll)
        if fall == "luecke":
            assert b["stunden"][2]["niederschlag_mm"] is None
    finally:
        client.close()
        _run(speicher.schliessen())
