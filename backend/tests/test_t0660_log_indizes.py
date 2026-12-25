"""T-0660: die grossen Log-Tabellen werden ueber einen Index gelesen.

Gemessen am 22.12.2026 an einer Kopie der Live-DB (932.947 Zeilen
`entscheidung_log`, 994.560 `wetter_vorhersage`): Ops-Timeline 123 -> 7 ms,
Historie ohne Zone 902 -> 0,1 ms, Forecast-Rueckfall 141 -> 24 ms.

Geprueft wird der Plan der tatsaechlich abgesetzten SQL, nicht der Quelltext.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from bewaesserung.speicher import Speicher

JETZT = datetime(2026, 12, 22, 9, 0)


@pytest.fixture
async def speicher(tmp_path):
    s = Speicher(str(tmp_path / "t.db"))
    await s.verbinden()
    yield s
    await s.schliessen()


async def _abgesetzt(speicher, ruf) -> list[str]:
    sql: list[str] = []
    await speicher._db.set_trace_callback(sql.append)
    try:
        await ruf()
    finally:
        await speicher._db.set_trace_callback(None)
    return sql


@pytest.mark.asyncio
@pytest.mark.parametrize("tabelle, ruf", [
    ("entscheidung_log", lambda s: s.hole_ops_timeline(JETZT - timedelta(days=1))),
    ("entscheidung_log", lambda s: s.hole_entscheidungen(limit=60)),
    ("wetter_vorhersage", lambda s: s.hole_forecast_stunden(
        "a", JETZT - timedelta(days=7), JETZT)),
])
async def test_abfrage_liest_nicht_die_ganze_tabelle(speicher, tabelle, ruf):
    abfragen = [
        q for q in await _abgesetzt(speicher, lambda: ruf(speicher))
        if f"FROM {tabelle}" in q
    ]
    assert len(abfragen) == 1
    async with speicher._db.execute("EXPLAIN QUERY PLAN " + abfragen[0]) as c:
        plan = [z["detail"] for z in await c.fetchall()]
    zugriff = next(p for p in plan if tabelle in p)
    assert "idx_entscheidung_zeit" in zugriff or (
        "idx_wetter_vorhersage_standort_zeit" in zugriff
    ), plan


@pytest.mark.asyncio
async def test_dedupe_nur_solange_der_unique_index_fehlt(speicher):
    def _dedupe(sql):
        return [q for q in sql if "DELETE FROM wetter_vorhersage" in q]

    assert not _dedupe(await _abgesetzt(speicher, speicher._migriere))
    await speicher._db.execute("DROP INDEX idx_wetter_vorhersage_uniq")
    assert len(_dedupe(await _abgesetzt(speicher, speicher._migriere))) == 1
    async with speicher._db.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'idx_wetter_vorhersage_uniq'"
    ) as c:
        assert await c.fetchone() is not None
