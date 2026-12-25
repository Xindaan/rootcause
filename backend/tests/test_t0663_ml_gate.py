"""T-0663: Gate, CLI und Band-Kalibrierung messen das ausgelieferte Modell."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import lightgbm as lgb
import pandas as pd
import pytest

from bewaesserung.ml import cli
from bewaesserung.ml import response_training as rt
from bewaesserung.ml.training import TrainingsPipeline
from bewaesserung.speicher import Speicher
from test_ml_band_scale import _synth_daten
from test_t0605_retrain_gate_fair import (
    ALT, _amtsinhaber_dir, _daten, _konfig, _lege_amtsinhaber_an, _retrain,
)
from test_t0610_e3_response_gate_fair import _pulse


class _RoSpeicher:
    async def hole_wartungs_fenster(self, nur_offen=False):
        return []

    async def schliessen(self):
        pass


@pytest.mark.parametrize("strategie", ["pro_zone", "global"])
@pytest.mark.parametrize("gut, mae, kw, gate_kw", [
    (False, 0.05, {}, {}),                       # nur der faire Vergleich nimmt an
    (True, 99.0, {}, {}),                        # nur der faire Vergleich lehnt ab
    (False, 99.0, {"schema_version": ALT, "extra_spalte": "x_alt"}, {}),
    (False, 0.05, {}, {"gate_gleiches_fenster": False}),
])
def test_cli_gate_check_urteilt_wie_der_dienst(
    tmp_path, monkeypatch, capsys, strategie, gut, mae, kw, gate_kw,
):
    df = _daten()
    d = _amtsinhaber_dir(tmp_path, strategie)
    _lege_amtsinhaber_an(d, df, gut=gut, mae_eingefroren=mae, **kw)
    vorher = sorted(p.name for p in d.iterdir())

    konfig = _konfig()
    konfig.ml_retrain = konfig.ml_retrain.model_copy(update={
        "gate_faktor": 0.99, "gate_faktor_pro_cluster": {"hecke": 0.99},
        "gate_vergleich_mindest_zeilen": 50, **gate_kw,
    })

    async def _speicher(_konfig, modus="ro"):
        return _RoSpeicher()

    monkeypatch.setattr(cli, "_lade_konfig", lambda: konfig)
    monkeypatch.setattr(cli, "_erstelle_speicher", _speicher)
    # Dienst zuerst auf einer Kopie der Lage; `_retrain` patcht den Extraktor.
    dienst_dir = tmp_path / "dienst"
    _lege_amtsinhaber_an(
        _amtsinhaber_dir(dienst_dir, strategie), df, gut=gut, mae_eingefroren=mae, **kw,
    )
    dienst = _retrain(dienst_dir, df, monkeypatch, strategie, **gate_kw)
    asyncio.run(cli.cmd_trainiere(argparse.Namespace(
        von=datetime(2026, 1, 1), bis=datetime(2026, 9, 1),
        ausgabe=str(tmp_path / "ml"), folds=3, quantile=True, gate_check=True,
        monotone_constraints=False, monotone_ab=False, live=False,
        cluster="hecke" if strategie == "pro_zone" else None,
    )))
    aus = capsys.readouterr().out
    assert f"Gate passiert:  {dienst['status'] == 'uebernommen'}" in aus, (dienst, aus)
    assert f"'gate_modus': '{dienst['gate_modus']}'" in aus
    assert sorted(p.name for p in d.iterdir()) == vorher


def test_cli_schreibt_nur_mit_schalter_in_die_live_modelle(tmp_path):
    live = tmp_path / "ml"
    assert cli._ziel_verzeichnis(live, live, live=False) == (tmp_path / "ml_probe").resolve()
    assert cli._ziel_verzeichnis(live / "response", live, live=False) == (
        tmp_path / "ml_probe" / "response"
    ).resolve()
    assert cli._ziel_verzeichnis(live, live, live=True) == live
    fremd = tmp_path / "ml_versuch"
    assert cli._ziel_verzeichnis(fremd, live, live=False) == fremd


@pytest.mark.parametrize("befehl", ["trainiere", "trainiere-response"])
def test_cli_ohne_live_laesst_den_modellbaum_unberuehrt(tmp_path, monkeypatch, befehl):
    """Ganzer Befehlsweg inkl. Parser-Default; trainiert wird eine Attrappe."""
    import bewaesserung.konfig as konfig_mod
    import bewaesserung.ml.features as features_mod
    import bewaesserung.ml.response_features as rf
    import bewaesserung.ml.training as training_mod

    live = tmp_path / "ml"
    live.mkdir()
    ziele: list[Path] = []

    async def _speicher(_konfig, modus="ro"):
        return _RoSpeicher()

    async def _response_df(*a, **kw):
        return pd.DataFrame({"zone_id": ["hecke"]})

    class _Extraktor:
        def __init__(self, *a):
            pass

        def setze_wartungs_fenster(self, _f):
            pass

        async def erstelle_trainingsdaten(self, von, bis):
            return _daten(30)

    class _Punkt:
        def __init__(self, modell_verzeichnis, **kw):
            ziele.append(Path(modell_verzeichnis))

        def trainiere(self, df):
            return {}

    class _Response:
        def __init__(self, zone_id, basis_verzeichnis, min_events):
            ziele.append(Path(basis_verzeichnis))

        def lauf(self, df):
            return argparse.Namespace(status="uebersprungen", grund=None)

    monkeypatch.setattr(konfig_mod, "ML_DATEN_PFAD", str(live))
    monkeypatch.setattr(cli, "_lade_konfig", _konfig)
    monkeypatch.setattr(cli, "_erstelle_speicher", _speicher)
    monkeypatch.setattr(features_mod, "FeatureExtraktor", _Extraktor)
    monkeypatch.setattr(training_mod, "TrainingsPipeline", _Punkt)
    monkeypatch.setattr(rf, "erstelle_response_features", _response_df)
    monkeypatch.setattr(rt, "ResponseTrainingsPipeline", _Response)
    argv = ["cli", befehl]
    if befehl == "trainiere":
        argv += ["--von", "2026-01-01", "--bis", "2026-02-01"]
    monkeypatch.setattr("sys.argv", argv)
    cli.main()
    assert len(ziele) == 1
    assert ziele[0].is_relative_to((tmp_path / "ml_probe").resolve())
    assert list(live.iterdir()) == []


def test_cli_info_mit_leerer_datenbank(tmp_path, monkeypatch, capsys):
    async def _speicher(_konfig, modus="ro"):
        sp = Speicher(str(tmp_path / "t.db"))
        await sp.verbinden()
        return sp

    monkeypatch.setattr(cli, "_lade_konfig", _konfig)
    monkeypatch.setattr(cli, "_erstelle_speicher", _speicher)
    asyncio.run(cli.cmd_info(argparse.Namespace()))
    assert "noch nicht schaetzbar" in capsys.readouterr().out


def test_response_cv_misst_mit_der_rundenzahl_des_endmodells(tmp_path, monkeypatch):
    runden = []
    echt = lgb.train

    def _merke(params, ds, num_boost_round, **kw):
        runden.append(num_boost_round)
        return echt(params, ds, num_boost_round=num_boost_round, **kw)

    monkeypatch.setattr(rt.lgb, "train", _merke)
    p = rt.ResponseTrainingsPipeline(
        zone_id="hecke", basis_verzeichnis=tmp_path, min_events=5,
    )
    df = _pulse(40)
    booster, _ = p._fit_lightgbm(df, ["dauer_s"], "delta_6h", None, {})
    assert len(runden) > 1 and set(runden) == {booster.current_iteration()}


def test_band_kalibrierung_nutzt_endmodell_runden_und_gap(tmp_path, monkeypatch):
    aufrufe = []
    echt = TrainingsPipeline._trainiere_holdout_quantil

    def _merke(self, df_train, horizont, feature_cols, alpha, delta_mode, runden):
        m = echt(self, df_train, horizont, feature_cols, alpha=alpha,
                 delta_mode=delta_mode, runden=runden)
        aufrufe.append((horizont, round(alpha * 100), m.current_iteration(),
                        pd.to_datetime(df_train["zeitstempel"]).max()))
        return m

    monkeypatch.setattr(TrainingsPipeline, "_trainiere_holdout_quantil", _merke)
    df = _synth_daten()
    erg = TrainingsPipeline(
        modell_verzeichnis=str(tmp_path), n_folds=3,
    ).trainiere_quantile(df)
    kalib_start = pd.to_datetime(df["zeitstempel"]).iloc[int(len(df) * 0.8)]
    assert len(aufrufe) == 6
    for h, q, runden, letzte in aufrufe:
        assert runden == erg[(h, q)].modell.current_iteration()
        assert letzte < kalib_start - timedelta(hours=24)
    # Sonst traefe auch die alte feste Zahl 50 zufaellig zu.
    assert {r for _, _, r, _ in aufrufe} != {50}
