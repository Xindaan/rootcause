"""T-0662: ein Wetter-Ereignis steht einmal in der DB, auch ueber Mitternacht.

Realfall 10./11.12.2026: Frost ab 08:00 wurde um 22:54 und um 00:00 je einmal
gespeichert und im Wochenreport doppelt gezaehlt.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from bewaesserung.modelle import WetterEreignisTyp, WetterStunde, WetterVorhersage
from bewaesserung.speicher import Speicher
from bewaesserung.wetter_ereignisse import pruefe_wetter_ereignisse

TAG = datetime(2026, 12, 10)


@pytest.fixture
async def speicher(tmp_path):
    s = Speicher(str(tmp_path / "t.db"))
    await s.verbinden()
    yield s
    await s.schliessen()


async def _laeufe(speicher, werte, von_h, bis_h):
    """Loop-Laeufe je Stunde; `werte(h)` = (Temperatur, Regen) zur Stunde h
    ab `TAG`."""
    v = WetterVorhersage(abfrage_zeitstempel=TAG, stunden=[
        WetterStunde(
            zeitstempel=TAG + timedelta(hours=h), temperatur=werte(h)[0],
            niederschlag_mm=werte(h)[1],
        ) for h in range(120)
    ])
    for h in range(von_h, bis_h):
        await pruefe_wetter_ereignisse(
            v, speicher, "o", jetzt=TAG + timedelta(hours=h, minutes=5))
    return sorted(
        await speicher.hole_wetter_ereignisse(), key=lambda e: e.zeitstempel)


@pytest.mark.asyncio
async def test_frostnacht_ueber_mitternacht_ist_ein_ereignis(speicher):
    # Frost 22 bis 9 Uhr, tiefster Wert um 5 Uhr.
    def nacht(h):
        return (-3.0 if h == 29 else -1.0 if 22 <= h <= 33 else 5.0), 0.0

    e = await _laeufe(speicher, nacht, 10, 40)
    assert len(e) == 1
    # Erste Erkennung um 10:05 sah nur bis 22 Uhr; der Eintrag wuchs mit.
    assert e[0].ende == TAG + timedelta(hours=33)
    assert e[0].details == "Min -3.0°C um 05:00"


@pytest.mark.asyncio
async def test_details_und_ende_beim_verlaengern(speicher):
    """Gate B4: das schon vergangene Minimum bleibt stehen, und der Abend
    darauf zieht das Ende der Nacht nicht ueber den Tag."""
    # Frost 18-09 Uhr, Minimum schon um 20 Uhr; naechster Frost ab 19 Uhr.
    def temp(h):
        if 18 <= h <= 33:
            return (-6.0 if h == 20 else -3.0), 0.0
        return (-1.0 if 43 <= h <= 50 else 5.0), 0.0

    erste, zweite = await _laeufe(speicher, temp, 15, 40)
    assert (erste.beginn, erste.ende) == (
        TAG + timedelta(hours=18), TAG + timedelta(hours=33))
    assert erste.details == "Min -6.0°C um 20:00"
    assert zweite.beginn == TAG + timedelta(hours=43)


@pytest.mark.asyncio
async def test_hitzetag_ist_ein_ereignis_je_standort(speicher):
    """Hitze zaehlt je Kalendertag (nicht Mittag bis Mittag), und zwei
    Standorte verdraengen sich nicht."""
    v = WetterVorhersage(abfrage_zeitstempel=TAG, stunden=[
        WetterStunde(zeitstempel=TAG + timedelta(hours=h),
                     temperatur=38.0 if 10 <= h <= 18 else 25.0)
        for h in range(48)
    ])
    for h in range(6, 18):
        for ort in ("a", "b"):
            await pruefe_wetter_ereignisse(
                v, speicher, ort, jetzt=TAG + timedelta(hours=h, minutes=5))
    assert sorted(
        (e.typ.value, e.standort_id) for e in await speicher.hole_wetter_ereignisse()
    ) == [("hitze", "a"), ("hitze", "b")]


@pytest.mark.asyncio
async def test_zwei_naechte_und_dauerfrost(speicher):
    def naechte(h):
        return (-1.0 if h % 24 <= 6 else 5.0), 0.0

    assert len(await _laeufe(speicher, naechte, 13, 56)) == 2
    # Drei Tage Dauerfrost: je Nacht ein Eintrag, keiner waechst endlos.
    await speicher._db.execute("DELETE FROM wetter_ereignis")
    e = await _laeufe(speicher, lambda h: (-2.0, 0.0), 13, 13 + 72)
    assert len(e) == 4
    assert all(x.ende - x.beginn < timedelta(hours=36) for x in e)


@pytest.mark.asyncio
async def test_starkregen_ueber_mitternacht_ist_ein_ereignis(speicher):
    def regen(h):
        return 10.0, (8.0 if 22 <= h <= 25 else 0.0)

    e = await _laeufe(speicher, regen, 12, 26)
    assert [x.typ for x in e] == [WetterEreignisTyp.STARKREGEN]


@pytest.mark.asyncio
async def test_kennzahl_heute_zaehlt_die_nacht_von_gestern_abend(speicher):
    """Abends erkannt, heute frueh noch Frost: steht heute in der Kennzahl."""
    def nacht(h):
        return (-1.0 if 26 <= h <= 30 else 5.0), 0.0

    await _laeufe(speicher, nacht, 15, 30)

    async def _anzahl(tag):
        r = await speicher.hole_ops_summary(tag + timedelta(hours=8))
        return r["wetter_warnungen"]

    assert await _anzahl(TAG + timedelta(days=1)) == 1
    assert await _anzahl(TAG + timedelta(days=2)) == 0
