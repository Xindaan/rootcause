"""T-0610 E3: Das Response-Retrain-Gate vergleicht fair.

Bis hier stand die CV-MAE des Kandidaten gegen die beim Training
eingefrorene `inverse_mae_s` des Amtsinhabers (gleiche Klasse wie T-0605).
Jetzt rechnet der Amtsinhaber auf den CV-Testzeilen des Kandidaten.

Die eingefrorene Zahl wird in den Tests bewusst verfaelscht: haengt die
Entscheidung noch an ihr, kippt das Ergebnis.
"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timedelta

import pytest

pytest.importorskip("lightgbm")
pytest.importorskip("pandas")

import numpy as np
import pandas as pd

from bewaesserung.modelle import (
    GardenaKonfig,
    GesamtKonfig,
    MlBewaesserungsResponseKonfig,
    WetterKonfig,
    WetterStandortKonfig,
    ZonenKonfig,
)
from bewaesserung.ml import response_retrain_job as job_modul
from bewaesserung.ml.response_retrain_job import MlResponseRetrainJob
from bewaesserung.ml.response_vorhersage import MLResponseService

ZONE = "waldblumenhain"


def _pulse(n: int, dauer_faktor_ab: int | None = None, seed: int = 3) -> pd.DataFrame:
    """n Giess-Pulse alle 6 h. Ab Index `dauer_faktor_ab` braucht dieselbe
    Wirkung die vierfache Dauer (Regimewechsel, z. B. neuer Tropfer)."""
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1, 6, 0)
    zeilen = []
    for i in range(n):
        dauer_s = float(rng.integers(300, 1800))
        lps = float(rng.uniform(0.05, 0.10))
        f_vor = float(rng.uniform(25, 60))
        et0 = float(rng.uniform(0.5, 3.5))
        delta = 0.02 * dauer_s * lps - 0.1 * f_vor - 0.2 * et0 + 10 + rng.normal(0, 0.3)
        if dauer_faktor_ab is not None and i >= dauer_faktor_ab:
            dauer_s *= 4
        zeilen.append({
            "zone_id": ZONE,
            "zeitstempel": (t0 + timedelta(hours=i * 6)).isoformat(),
            "event_id": i + 1, "shared_valve": False,
            "dauer_s": int(dauer_s), "liter_pro_sekunde": lps,
            "f_vor": f_vor, "f_vor_gradient_3h": 0.0, "f_vor_gradient_24h": 0.0,
            "et0_nach_6h": et0, "niederschlag_nach_24h": 0.0,
            "temperatur_ereignis": 15.0, "vpd_mittel": 1.0,
            "jahreszeit_sin": math.sin(2 * math.pi * i / 365),
            "jahreszeit_cos": math.cos(2 * math.pi * i / 365),
            "tageszeit_sin": 1.0, "tageszeit_cos": 0.0,
            "delta_6h": delta, "delta_12h": delta * 0.9, "delta_24h": delta * 0.6,
        })
    return pd.DataFrame(zeilen)


@pytest.fixture(autouse=True)
def _reset_singleton():
    MLResponseService.zuruecksetzen()
    yield
    MLResponseService.zuruecksetzen()


def _job(tmp_path) -> MlResponseRetrainJob:
    konfig = GesamtKonfig(
        gardena=GardenaKonfig(client_id="t"),
        zonen=[ZonenKonfig(zone_id=ZONE, name="W", ventil_kanal=1)],
        wetter=WetterKonfig(standorte=[WetterStandortKonfig(
            id="o", breite=52.52, laenge=13.405,
        )]),
    )
    resp = MlBewaesserungsResponseKonfig(aktiv=True, min_events=5, gate_mae_faktor=0.5)
    return MlResponseRetrainJob(
        speicher=None, konfig=konfig, response_konfig=resp,
        basis_verzeichnis=tmp_path,
    )


def _amtsinhaber(tmp_path, job, eingefrorene_mae: float) -> str:
    """Trainiert den Amtsinhaber auf 30 Pulsen (bis 08.01.) und setzt seine
    eingefrorene MAE auf einen falschen Wert."""
    df = _pulse(30)
    erg = asyncio.run(job._retrain_zone(ZONE, df, datetime(2026, 1, 9), "initial"))
    assert erg["status"] == "uebernommen"
    meta = (tmp_path / ZONE / f"aktuell_{ZONE}_metadata.json").resolve()
    daten = json.loads(meta.read_text())
    daten["inverse_mae_s"] = eingefrorene_mae
    meta.write_text(json.dumps(daten))
    return erg["version"]


def test_t0610_e3_veralteter_amtsinhaber_wird_ersetzt(tmp_path):
    """Regimewechsel ab Puls 30: der Amtsinhaber liegt auf den neuen Pulsen
    weit daneben. Eingefroren behauptet er 1 s MAE -- das alte Gate haette
    jeden Kandidaten abgelehnt."""
    job = _job(tmp_path)
    alt_version = _amtsinhaber(tmp_path, job, eingefrorene_mae=1.0)

    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(90, dauer_faktor_ab=30), datetime(2026, 1, 24), "zeit",
    ))

    assert erg["gate_modus"] == "gleiche_testzeilen"
    assert erg["gate_vergleich_n"] >= job_modul.GATE_VERGLEICH_MINDEST_ZEILEN
    assert erg["mae_alt_eingefroren_inverse_s"] == 1.0
    assert erg["status"] == "uebernommen"
    assert erg["mae_neu_inverse_s"] <= 0.5 * erg["mae_alt_inverse_s"]
    assert erg["version"] != alt_version


def test_t0610_e3_kandidat_nicht_besser_wird_abgelehnt(tmp_path, monkeypatch):
    """Kein Regimewechsel: der Kandidat ist auf denselben Zeilen deutlich
    schlechter (1200 gegen 1000 s). Eingefroren behauptet der Amtsinhaber
    1e6 s -- das alte Gate haette jeden Kandidaten durchgewunken. Das MAE-Paar
    kommt deterministisch aus dem Vergleich (kein LightGBM-Rauschen)."""
    erg, alt_ist_aktuell = _gate_fall(
        tmp_path, monkeypatch, "gleiche_testzeilen", 1000.0, 1200.0,
        eingefroren_alt=1e6,
    )

    assert erg["gate_modus"] == "gleiche_testzeilen"
    assert erg["status"] == "abgelehnt"
    assert erg["mae_alt_inverse_s"] == 1000.0
    assert alt_ist_aktuell  # Rollback


def test_t0610_e3_zu_wenig_zeilen_faellt_auf_eingefrorenes_gate(tmp_path):
    """Liegen zu wenige Testzeilen nach dem Amtsinhaber-Training, gilt das
    alte Gate (Status quo), mit Grund im Ergebnis."""
    job = _job(tmp_path)
    _amtsinhaber(tmp_path, job, eingefrorene_mae=1e6)

    # Nur 6 Pulse nach dem 09.01. + 24 h.
    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(42), datetime(2026, 1, 12), "zeit",
    ))

    assert erg["gate_modus"] == "eingefroren"
    assert erg["gate_grund"] == "zu_wenig_zeilen_nach_amtsinhaber_training"
    assert erg["status"] == "uebernommen"
    assert erg["mae_alt_inverse_s"] == 1e6


# T-0646: Faktor je gate_modus. Echtes _retrain_zone UND echtes _gate_werte;
# ersetzt wird nur die Quelle der MAE-Zahlen (Vergleich auf gleichen
# Testzeilen bzw. die Kandidaten-MAE der Pipeline), damit die Zahlen exakt
# anliegen und die Modus-Zuordnung in `_gate_werte` mitgeprueft wird.


def _gate_fall(
    tmp_path, monkeypatch, modus: str, mae_alt: float, mae_neu: float,
    resp_update: dict | None = None, eingefroren_alt: float | None = None,
):
    from bewaesserung.ml import gate_vergleich, response_training

    job = _job(tmp_path)
    if resp_update:
        job._resp = job._resp.model_copy(update=resp_update)
    if eingefroren_alt is None:
        eingefroren_alt = mae_alt if modus == "eingefroren" else 123456.0
    alt_version = _amtsinhaber(tmp_path, job, eingefrorene_mae=eingefroren_alt)

    if modus == "gleiche_testzeilen":
        monkeypatch.setattr(
            gate_vergleich, "vergleiche_inverse_auf_gleichen_testzeilen",
            lambda *a, **k: {"moeglich": True, "mae_alt": mae_alt,
                             "mae_neu": mae_neu, "n": 40, "ab": "x"},
        )
    else:
        monkeypatch.setattr(
            gate_vergleich, "vergleiche_inverse_auf_gleichen_testzeilen",
            lambda *a, **k: {"moeglich": False,
                             "grund": "zu_wenig_zeilen_nach_amtsinhaber_training"},
        )
        orig_lauf = response_training.ResponseTrainingsPipeline.lauf

        def _lauf(self, df, jetzt):
            erg = orig_lauf(self, df, jetzt)
            erg.inverse_mae_s = mae_neu
            return erg
        monkeypatch.setattr(
            response_training.ResponseTrainingsPipeline, "lauf", _lauf,
        )

    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(90), datetime(2026, 1, 24), "zeit",
    ))
    link = tmp_path / ZONE / f"aktuell_{ZONE}_inverse.lgbm"
    return erg, link.resolve().parent.name == alt_version


@pytest.mark.parametrize("mae_neu,status", [
    (850.0, "uebernommen"),      # 15 % besser: heute durch, vorher abgelehnt
    (900.0, "uebernommen"),      # Grenze exakt 0.9 * mae_alt
    (900.1, "abgelehnt"),        # knapp darueber
    (950.0, "abgelehnt"),
])
def test_t0646_gleiche_testzeilen_faktor_09(tmp_path, monkeypatch, mae_neu, status):
    erg, alt_ist_aktuell = _gate_fall(
        tmp_path, monkeypatch, "gleiche_testzeilen", 1000.0, mae_neu,
    )
    assert erg["gate_modus"] == "gleiche_testzeilen"
    assert erg["status"] == status
    assert alt_ist_aktuell == (status == "abgelehnt")
    if status == "abgelehnt":
        assert erg["gate_mae_faktor"] == 0.9  # verwendeter Faktor im Ergebnis


def test_t0646_live_fall_bambuswald_wird_uebernommen(tmp_path, monkeypatch):
    """Log 17.11.2026: mae_alt 3171,9 -> mae_neu 1852,3 (gleiche_testzeilen)
    wurde mit Faktor 0.5 abgelehnt."""
    erg, alt_ist_aktuell = _gate_fall(
        tmp_path, monkeypatch, "gleiche_testzeilen", 3171.9, 1852.3,
    )
    assert erg["status"] == "uebernommen"
    assert not alt_ist_aktuell


@pytest.mark.parametrize("mae_neu,status", [
    (850.0, "abgelehnt"),        # wuerde 0.9 bestehen, 0.5 gilt weiter
    (500.0, "uebernommen"),      # Grenze exakt 0.5 * mae_alt
    (500.1, "abgelehnt"),
])
def test_t0646_eingefroren_faktor_05(tmp_path, monkeypatch, mae_neu, status):
    erg, alt_ist_aktuell = _gate_fall(
        tmp_path, monkeypatch, "eingefroren", 1000.0, mae_neu,
    )
    assert erg["gate_modus"] == "eingefroren"
    assert erg["status"] == status
    assert alt_ist_aktuell == (status == "abgelehnt")
    if status == "abgelehnt":
        assert erg["gate_mae_faktor"] == 0.5


@pytest.mark.parametrize("modus,mae_neu,status,faktor", [
    ("gleiche_testzeilen", 750.0, "abgelehnt", 0.7),
    ("gleiche_testzeilen", 650.0, "uebernommen", None),
    ("eingefroren", 400.0, "abgelehnt", 0.3),
    ("eingefroren", 250.0, "uebernommen", None),
])
def test_t0646_konfigwerte_wirken_im_job(
    tmp_path, monkeypatch, modus, mae_neu, status, faktor,
):
    """Nicht-Default-Faktoren: der Job liest die Konfig, kein Literal."""
    erg, _ = _gate_fall(
        tmp_path, monkeypatch, modus, 1000.0, mae_neu,
        resp_update={"gate_mae_faktor_gleiche_testzeilen": 0.7,
                     "gate_mae_faktor": 0.3},
    )
    assert erg["gate_modus"] == modus
    assert erg["status"] == status
    if faktor is not None:
        assert erg["gate_mae_faktor"] == faktor


# T-0648: Amtsinhaber ohne brauchbare eingefrorene MAE.


@pytest.mark.parametrize("alt", [None, float("nan")])
@pytest.mark.parametrize("vergleich_geht", [False, True])
def test_t0648_ohne_alte_mae_zaehlt_nur_der_faire_vergleich(
    tmp_path, monkeypatch, alt, vergleich_geht,
):
    """Vorher: None -> "kein Amtsinhaber", NaN -> jeder Vergleich falsch; beide
    Male wurde der Kandidat ungeprueft uebernommen."""
    monkeypatch.setattr(job_modul, "GATE_VERGLEICH_MINDEST_ZEILEN",
                        10 if vergleich_geht else 10**6)
    job = _job(tmp_path)
    alt_version = _amtsinhaber(tmp_path, job, eingefrorene_mae=alt)

    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(90, dauer_faktor_ab=30), datetime(2026, 1, 24), "zeit",
    ))

    link = tmp_path / ZONE / f"aktuell_{ZONE}_inverse.lgbm"
    alt_ist_aktuell = link.resolve().parent.name == alt_version
    assert erg["mae_alt_eingefroren_inverse_s"] is None
    if vergleich_geht:
        assert erg["gate_modus"] == "gleiche_testzeilen"
        assert erg["status"] == "uebernommen"
        assert not alt_ist_aktuell
    else:
        assert erg["status"] == "abgelehnt"
        assert erg["grund"] == "amtsinhaber_ohne_mae"
        assert alt_ist_aktuell


def test_t0648_weggeschobene_links_bleiben_der_weg_zur_neuen_baseline(tmp_path):
    """T-0396: `aktuell_*` wegverschieben -> naechster Lauf ist Erstlauf."""
    job = _job(tmp_path)
    _amtsinhaber(tmp_path, job, eingefrorene_mae=1.0)
    for link in (tmp_path / ZONE).glob(f"aktuell_{ZONE}_*"):
        link.unlink()

    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(42), datetime(2026, 1, 12), "zeit",
    ))

    assert erg["status"] == "uebernommen"
    assert erg["gate_modus"] == "kein_amtsinhaber"


def test_t0648_rollback_entfernt_links_des_kandidaten(tmp_path):
    """Amtsinhaber ohne Metadaten-Link: die des Kandidaten duerfen nach der
    Ablehnung nicht neben dem alten Modell stehenbleiben."""
    job = _job(tmp_path)
    alt_version = _amtsinhaber(tmp_path, job, eingefrorene_mae=1.0)
    meta = tmp_path / ZONE / f"aktuell_{ZONE}_metadata.json"
    meta.unlink()

    erg = asyncio.run(job._retrain_zone(
        ZONE, _pulse(90), datetime(2026, 1, 24), "zeit",
    ))

    assert erg["status"] == "abgelehnt"
    assert not meta.is_symlink()
    link = tmp_path / ZONE / f"aktuell_{ZONE}_inverse.lgbm"
    assert link.resolve().parent.name == alt_version


def test_t0648_kandidat_mit_nan_mae_geht_nicht_live(tmp_path, monkeypatch):
    from bewaesserung.ml.response_training import ResponseTrainingsPipeline
    monkeypatch.setattr(
        ResponseTrainingsPipeline, "_trainiere_inverse",
        lambda self, *a: (float("nan"), float("nan")),
    )
    monkeypatch.setattr(
        ResponseTrainingsPipeline, "_letzter_cv_test", None, raising=False,
    )
    erg = asyncio.run(_job(tmp_path)._retrain_zone(
        ZONE, _pulse(30), datetime(2026, 1, 9), "initial",
    ))
    assert erg["status"] == "uebersprungen"
    assert not list((tmp_path / ZONE).glob("aktuell_*"))
