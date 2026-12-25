"""T-0654 (Gate B5): eine lueckenhafte Abfrage ueberdeckt keinen echten Wert."""

from datetime import datetime, timedelta

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bewaesserung.ml.physik_diagnose import hole_et0_zukunft
from bewaesserung.ml.state_space_diagnose import hole_wetter_stunden_zukunft
from bewaesserung.modelle import WetterStunde, WetterVorhersage
from bewaesserung.speicher import Speicher

T = datetime(2026, 12, 1, 6, 0)


async def test_juengste_abfrage_ohne_werte_zaehlt_nicht(tmp_path):
    s = Speicher(str(tmp_path / "t.db"))
    await s.verbinden()
    try:
        # Stunde 0: aeltere Abfrage echt, juengere leer. Stunde 1: nur leer.
        await s._db.executemany(
            "INSERT INTO wetter_vorhersage (abfrage_zeitstempel, "
            "vorhersage_zeitstempel, niederschlag_mm, et0_mm, standort_id) "
            "VALUES (?, ?, ?, ?, 'o')",
            [((T - timedelta(hours=a)).isoformat(),
              (T + timedelta(hours=h)).isoformat(), r, e)
             for a, h, r, e in ((3, 0, 1.0, 0.2), (1, 0, None, None),
                                (1, 1, None, None))],
        )
        await s._db.commit()
        bis = T + timedelta(hours=2)
        assert await s.hole_forecast_stunden("o", T, bis) == {T: (1.0, 0.2)}
        kombiniert = await s.hole_wetter_kombiniert("o", T, bis)
        assert [(k.zeitstempel, k.niederschlag_mm, k.et0_mm) for k in kombiniert] == [
            (T, 1.0, 0.2)]
    finally:
        await s.schliessen()


async def test_prognosen_rechnen_leere_stunden_als_null():
    """Gate B6: eine Stunde ohne Werte darf die Prognose nicht abbrechen."""
    v = WetterVorhersage(abfrage_zeitstempel=T, stunden=[
        WetterStunde(zeitstempel=T + timedelta(hours=h), temperatur=5.0,
                     et0_mm=w, niederschlag_mm=w)
        for h, w in ((1, 0.3), (2, None), (3, 0.1))
    ])
    manager = MagicMock()
    manager.standard_client.hole_vorhersage = AsyncMock(return_value=v)
    kw = dict(zone_id="z", konfig=SimpleNamespace(standorte=[]),
              wetter_manager=manager, jetzt=T)
    assert await hole_et0_zukunft(**kw) == [0.3, 0.0, 0.1]
    assert await hole_wetter_stunden_zukunft(**kw) == ([0.3, 0.0, 0.1],) * 2
