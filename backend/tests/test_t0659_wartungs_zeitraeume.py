"""T-0659: ein beendetes Wartungsfenster bleibt aus allen Fits heraus.

Skalen-Mapping, k_basis und Schwellen-Vorschlag lasen nur OFFENE Fenster, das
Response-Training gar keine: mit dem Beenden der Wartung wurden die gestoerten
Messwerte zu Fit-Daten. Jeder Test rechnet erst ohne Fenster (die Daten tragen
den Fit) und dann mit beendetem Fenster ueber denselben Daten.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from bewaesserung.ml.k_basis_fit_job import KbasisFitJob
from bewaesserung.modelle import (
    Ausloser,
    DatenQuelle,
    MlPhysikDiagnoseKonfig,
    MlSkalenMappingKonfig,
    SensorMessung,
    VentilAktion,
    VentilEreignis,
    ZonenKonfig,
)
from bewaesserung.schwellen_vorschlag import berechne_vorschlaege_fuer_alle
from bewaesserung.skalen_mapping_fit_job import SkalenMappingFitJob
from bewaesserung.speicher import Speicher
import test_k_basis_fit_job as kb
import test_ml_response_features as rf
import test_skalen_mapping_fit_job as sk

JETZT = datetime(2026, 5, 27, 12, 0)


@pytest.fixture
async def speicher(tmp_path):
    s = Speicher(str(tmp_path / "t.db"))
    await s.verbinden()
    yield s
    await s.schliessen()


async def _beendetes_fenster(s, zone_id, von, bis):
    fid = await s.starte_wartungs_fenster(zone_id, "Sensor umgesetzt", von)
    assert await s.beende_wartungs_fenster(fid, bis)


async def _messung(s, t, zone, wert):
    await s.speichere_messung(SensorMessung(
        zeitstempel=t, zone_id=zone, geraet_id="g1",
        boden_feuchte=wert, quelle=DatenQuelle.GARDENA,
    ))


@pytest.mark.asyncio
async def test_zeitraeume_offen_und_beendet(speicher):
    await _beendetes_fenster(
        speicher, "hecke", JETZT - timedelta(days=9), JETZT - timedelta(days=7))
    await speicher.starte_wartungs_fenster("hecke", "offen", JETZT)
    z = await speicher.hole_wartungs_zeitraeume(JETZT)
    assert sorted(z["hecke"]) == [
        (JETZT - timedelta(days=9), JETZT - timedelta(days=7)),
        (JETZT, JETZT + timedelta(days=1)),
    ]


@pytest.mark.asyncio
async def test_skalen_mapping(speicher):
    zone = "waldblumenhain"
    await sk._schreibe_paar_serie(
        speicher, zone, n=200, a_wahr=1.2, b_wahr=-10.0, jetzt=JETZT)

    async def _n_obs():
        job = SkalenMappingFitJob(speicher, sk._baue_konfig(), MlSkalenMappingKonfig(
            aktiv=True, min_obs=20, min_spannweite_pp=15.0, max_residual_pp=5.0))
        assert await job.aktualisiere_wenn_faellig(JETZT)
        return (await speicher.hole_skalen_mapping(zone, "fyta"))["n_obs"]

    ohne = await _n_obs()
    await _beendetes_fenster(
        speicher, zone, JETZT - timedelta(days=10), JETZT - timedelta(days=5))
    # 5 Tage zu 8 Paaren je Tag fallen weg.
    assert 38 <= ohne - await _n_obs() <= 42


@pytest.mark.asyncio
async def test_k_basis(speicher):
    et0 = 0.1042
    for tage in (20, 15, 10, 5):
        start = JETZT - timedelta(days=tage)
        for t, aktion, dauer in (
            (start, VentilAktion.SCHLIESSEN, 1800),
            (start + timedelta(hours=60), VentilAktion.OEFFNEN, 0),
        ):
            await speicher.speichere_ventil_ereignis(VentilEreignis(
                zeitstempel=t, zone_id="z1", ventil_id="v1", aktion=aktion,
                dauer_sekunden=dauer, ausloser=Ausloser.MANUELL))
        for h in (1, 3, 6, 12, 24, 36, 48):
            await _messung(speicher, start + timedelta(hours=h), "z1",
                           20.0 + 50.0 * math.exp(-0.02 * h))
    await speicher._db.executemany(
        "INSERT OR IGNORE INTO wetter_archiv (zeitstempel, standort_id, "
        "niederschlag_mm, temperatur, et0_mm, abgerufen_am) "
        "VALUES (?, 'standort_a', 0.0, 20.0, ?, ?)",
        [((JETZT - timedelta(hours=t)).isoformat(), et0, JETZT.isoformat())
         for t in range(30 * 24)],
    )
    await speicher._db.commit()

    async def _n_phasen():
        job = KbasisFitJob(speicher, kb._baue_konfig(), MlPhysikDiagnoseKonfig(
            aktiv=True, min_phasen=2, min_phasen_dauer_h=6,
            max_phasen_dauer_h=72, et0_basis_mm_pro_h=et0))
        assert await job.aktualisiere_wenn_faellig(JETZT)
        return (await speicher.hole_k_basis("z1"))["n_phasen"]

    ohne = await _n_phasen()
    # Gate B6: das Fenster einer anderen Zone aendert nichts.
    await _beendetes_fenster(speicher, "z2", JETZT - timedelta(days=30), JETZT)
    assert await _n_phasen() == ohne
    await _beendetes_fenster(
        speicher, "z1", JETZT - timedelta(days=15, hours=1),
        JETZT - timedelta(days=12))
    assert await _n_phasen() == ohne - 1


@pytest.mark.asyncio
async def test_schwellen_vorschlag(speicher):
    zonen = [ZonenKonfig(zone_id="z1", name="Z", feuchte_schwelle_min=40,
                         feuchte_schwelle_max=80)]
    stoerung = JETZT - timedelta(days=14)
    for i in range(60):
        await _messung(speicher, stoerung + timedelta(minutes=i), "z1", 0.0)
    for i in range(250):
        await _messung(speicher, JETZT - timedelta(hours=i), "z1", 60.0 + i % 20)

    async def _min():
        return (await berechne_vorschlaege_fuer_alle(
            speicher, zonen, jetzt=JETZT))[0].min_vorschlag

    assert await _min() < 10
    await _beendetes_fenster(
        speicher, "z1", stoerung, stoerung + timedelta(hours=1))
    assert await _min() > 55


@pytest.mark.asyncio
async def test_response_training(speicher):
    tag = datetime(2026, 4, 10, 6, 0)
    for t in (tag, tag + timedelta(days=2)):
        await rf._setup_standard_wetter(speicher, t)
        t_event = t + timedelta(hours=2)
        await _messung(speicher, t_event - timedelta(minutes=45), "waldblumenhain", 40.0)
        await _messung(speicher, t_event + timedelta(hours=6), "waldblumenhain", 55.0)
        await rf._logge_event(
            speicher, t_event, 600, "waldblumenhain", "uuid-A:1", Ausloser.MANUELL)

    async def _tage():
        df = await rf.erstelle_response_features(
            speicher, rf._konfig(), von=tag, bis=tag + timedelta(days=3))
        return sorted(df["zeitstempel"].str[:10])

    await _beendetes_fenster(speicher, "hecke", tag, tag + timedelta(days=3))
    assert await _tage() == ["2026-04-10", "2026-04-12"]
    # Fenster beginnt erst nach dem Guss, liegt aber im 24-h-Label.
    await _beendetes_fenster(
        speicher, "waldblumenhain", tag + timedelta(hours=10), tag + timedelta(hours=20))
    assert await _tage() == ["2026-04-12"]
