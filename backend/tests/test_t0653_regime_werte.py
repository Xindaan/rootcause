"""T-0653: Optimum, Kritisch- und Stop-Schwelle folgen dem Feuchte-Regime.

Vorher rechnete der Klassifikator mit Winterwerten, Dashboard, Dosisziel,
Kanal-Reihenfolge und Lead-Divergenz mit den Sommerwerten der Zone.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import bewaesserung
from bewaesserung import benachrichtigung
from bewaesserung.entscheidung import _kanal_dose_ziel
from bewaesserung.leck_detektor import KanalRolle, LeckDetektor
from bewaesserung.main import _akut_score
from bewaesserung.modelle import (
    BenachrichtigungsKonfig,
    BewaesserungsStrategie,
    FeuchteRegime,
    SensorMessung,
    DatenQuelle,
    SensorWarnungTyp,
    ZonenKonfig,
    ZonenModus,
)
from bewaesserung.speicher import Speicher
from test_entscheidung import baue_motor

WINTER = datetime(2026, 12, 22, 6, 0)
SOMMER = datetime(2026, 7, 15, 6, 0)


def _zone(zone_id: str = "hecke", **extra) -> ZonenKonfig:
    felder = dict(
        zone_id=zone_id, name=zone_id, modus=ZonenModus.AUTOMATIK, ventil_kanal=2,
        feuchte_schwelle_min=32.0, feuchte_schwelle_max=60.0, feuchte_kritisch=22.0,
        optimum_feuchte_min=38.0, optimum_feuchte_max=50.0,
        max_dauer_sekunden=3600, delta_pp_pro_minute=1.0,
        bewaesserungs_strategie=BewaesserungsStrategie.KORRIDOR,
        feuchte_regime=[FeuchteRegime(
            name="winter", von_mm_dd="11-15", bis_mm_dd="03-15",
            feuchte_schwelle_min=22.0, feuchte_schwelle_max=45.0,
            feuchte_kritisch=14.0, optimum_min=28.0, optimum_max=38.0,
        )],
    )
    felder.update(extra)
    return ZonenKonfig(**felder)


def test_dosisziel_und_akut_score_folgen_dem_regime():
    zone = _zone()
    assert _kanal_dose_ziel(zone, 22.0, jetzt=WINTER) == 38.0
    assert _kanal_dose_ziel(zone, 32.0, jetzt=SOMMER) == 50.0
    assert _akut_score(zone, 20.0, WINTER) == 6.0
    assert _akut_score(zone, 20.0, SOMMER) == -2.0


def test_dauer_zielt_auf_das_optimum_des_regimes():
    motor, _ = baue_motor(_zone(), feuchte=20.0)
    dauern = [
        motor._dauer_fuer_sicherheitsabstand(
            _zone(), aktuelle_feuchte=20.0, welkepunkt=10.0, sicherheits_tage=1.0,
            decay_pp_pro_tag=1.0, et0_6h=0.0, jetzt=jetzt,
        ) for jetzt in (WINTER, SOMMER)
    ]
    assert dauern == [18 * 60, 30 * 60]


@pytest.mark.asyncio
async def test_giess_erinnerung_nutzt_die_regime_schwelle(monkeypatch):
    """25 % liegen unter der Sommer-, aber ueber der Winterschwelle."""
    gesendet = []

    async def _sende(_self, _empfaenger, text):
        gesendet.append(text)
        return True

    monkeypatch.setattr(benachrichtigung.Benachrichtiger, "_sende_imessage", _sende)
    zone = _zone(
        modus=ZonenModus.MONITORING,
        benachrichtigung=BenachrichtigungsKonfig(empfaenger="attrappe"),
    )
    for jetzt, erwartet in ((WINTER, 0), (SOMMER, 1)):
        class _Uhr(datetime):
            @classmethod
            def now(cls, tz=None, _t=jetzt):
                return _t
        monkeypatch.setattr(benachrichtigung, "datetime", _Uhr)
        await benachrichtigung.Benachrichtiger().pruefe_und_sende(zone, 25.0)
        assert len(gesendet) == erwartet


@pytest.mark.asyncio
@pytest.mark.parametrize("strategie_faellt_aus", [False, True])
async def test_kanalpfad_dosiert_nach_dem_regime_von_jetzt(strategie_faellt_aus):
    """Gate B2: `pruefe_kanal` muss `jetzt` bis zum Dosisziel durchreichen,
    auch im Ersatzpfad ohne Strategieziel."""
    dauern = []
    for jetzt in (WINTER, SOMMER):
        zone = _zone()
        motor, _ = baue_motor(zone, feuchte=20.0, jetzt=jetzt)
        if strategie_faellt_aus:
            motor._strategie_verdict_pro_zone = AsyncMock(side_effect=RuntimeError)
        e = await motor.pruefe_kanal(2, [zone])
        assert e.soll_bewaessern, e.begruendung
        dauern.append(e.dauer_sekunden)
    # 1 pp je Minute: bis 38 % im Winter, bis 50 % im Sommer.
    assert dauern == [18 * 60, 30 * 60]


@pytest.mark.asyncio
@pytest.mark.parametrize("feuchte", [20.0, 42.0])
async def test_vorhersage_zeigt_das_optimum_des_regimes(feuchte):
    """Beide Rueckgabewege: Bedarf (20 %) und FEUCHTE_OK (42 %)."""
    for jetzt, soll in ((WINTER, (28.0, 38.0)), (SOMMER, (38.0, 50.0))):
        zone = _zone()
        motor, _ = baue_motor(zone, feuchte=feuchte, jetzt=jetzt)
        e = await motor.vorhersage_zone(zone.zone_id)
        assert (e.optimum_min, e.optimum_max) == soll


@pytest.mark.asyncio
async def test_max_stop_nutzt_die_obergrenze_des_regimes():
    """57 %: im Winter ueber 45+10, im Sommer unter 60+10."""
    ergebnisse = []
    for jetzt in (WINTER, SOMMER):
        zone = _zone()
        motor, _ = baue_motor(zone, feuchte=57.0, jetzt=jetzt)
        stop, _ = await motor.pruefe_kanal_max_stop(2, [zone])
        ergebnisse.append(stop)
    assert ergebnisse == [True, False]


@pytest.mark.asyncio
async def test_lead_divergenz_loest_schwellen_zum_pruefzeitpunkt_auf(tmp_path):
    """Dieselbe Rolle (= derselbe Dienstlauf) ueber den Regimewechsel hinweg."""
    stumm = _zone("stumm", kanal_trigger_ausschluss=True)
    lead = _zone("lead")
    topologie = {
        z.zone_id: KanalRolle(
            kanal=2, ausgeschlossen=z.kanal_trigger_ausschluss,
            feuchte_kritisch=z.feuchte_kritisch,
            feuchte_schwelle_min=z.feuchte_schwelle_min, zone=z,
        ) for z in (stumm, lead)
    }
    speicher = Speicher(str(tmp_path / "t.db"))
    await speicher.verbinden()
    try:
        detektor = LeckDetektor(speicher, kanal_topologie=topologie)

        async def warnt(jetzt, stumm_pct, lead_pct):
            for zid, wert in (("stumm", stumm_pct), ("lead", lead_pct)):
                await speicher.speichere_messung(SensorMessung(
                    zeitstempel=jetzt - timedelta(minutes=10), geraet_id=zid,
                    zone_id=zid, quelle=DatenQuelle.GARDENA, boden_feuchte=wert,
                ))
            await detektor._pruefe_lead_divergenz("stumm", jetzt)
            return any(
                w.typ == SensorWarnungTyp.LEAD_DIVERGENZ
                for w in await speicher.offene_sensor_warnungen("stumm")
            )

        assert await warnt(SOMMER, 18.0, 40.0)
        # 18 % liegt im Winter ueber dem Kritisch-Wert 14.
        assert not await warnt(WINTER, 18.0, 40.0)
        # Lead 25 %: im Winter satt (22), im Sommer haette er gegossen (32).
        assert await warnt(WINTER + timedelta(hours=3), 10.0, 25.0)
    finally:
        await speicher.schliessen()


REGIME_FELDER = {
    "optimum_feuchte_min", "optimum_feuchte_max", "feuchte_kritisch",
    "feuchte_schwelle_min", "feuchte_schwelle_max",
}
# (Datei, Funktion, Feld): warum hier bewusst der Basiswert steht.
ERLAUBT = {
    # kennt kein `jetzt`; alle Aufrufer mit Regime uebergeben `ziel_schwelle`
    ("entscheidung.py", "_berechne_dauer", "feuchte_schwelle_min"),
    # Rueckfall ohne Zone, siehe KanalRolle.zone
    ("leck_detektor.py", "kritisch", "feuchte_kritisch"),
    ("leck_detektor.py", "giess_schwelle", "feuchte_schwelle_min"),
    # Konstruktion: Saettigungsgrenze des Bodens bzw. Startwerte der Rolle
    ("main.py", "_baue_dienste", "feuchte_schwelle_max"),
    ("main.py", "_baue_dienste", "feuchte_kritisch"),
    ("main.py", "_baue_dienste", "feuchte_schwelle_min"),
}


def test_kein_direkter_zugriff_auf_regime_felder():
    """Klassen-Waechter: neue Zugriffe muessen ueber `effektiv_*` gehen."""
    wurzel = Path(bewaesserung.__file__).parent
    funde = set()
    for name in (
        "entscheidung.py", "entscheidung_pro_zone.py", "main.py", "watchdog.py",
        "leck_detektor.py", "benachrichtigung.py", "schwellen_vorschlag.py",
        "api_server.py",
    ):
        def besuche(knoten, funktion):
            if isinstance(knoten, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funktion = knoten.name
            if isinstance(knoten, ast.Attribute) and knoten.attr in REGIME_FELDER:
                funde.add((name, funktion, knoten.attr))
            for kind in ast.iter_child_nodes(knoten):
                besuche(kind, funktion)

        besuche(ast.parse((wurzel / name).read_text(encoding="utf-8")), None)
    assert funde == ERLAUBT
