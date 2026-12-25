"""T-0681 b: Kanal-zu-Valve-Mapping meldet nur Kanaele ohne jede passende Zone."""
from __future__ import annotations

from types import SimpleNamespace

from structlog.testing import capture_logs

from bewaesserung.gardena_client import GardenaClient


def _client(valves: dict) -> GardenaClient:
    c = GardenaClient(client_id="test", client_secret="test")
    geraet = SimpleNamespace(type="SMART_IRRIGATION_CONTROL", name="DSWC 1", valves=valves)
    c._smart_system = SimpleNamespace(
        locations={"loc": SimpleNamespace(devices={"dswc1": geraet})},
    )
    c._location_id = "loc"
    return c


VALVES = {"v1": {"name": "Waldblumenhain"}, "v2": {"name": "Bambus"}}


def test_zweite_zone_ohne_ventil_name_meldet_kanal_nicht_ungemappt():
    c = _client(VALVES)
    with capture_logs() as logs:
        mapping = c.baue_kanal_zu_valve_id("dswc1", [
            (1, None, "Waldblumenhain"),
            (2, "Bambus", "Bambuswald"),
            (2, None, "Bambuswald Yogaraum"),
        ])
    assert mapping == {1: "v1", 2: "v2"}
    assert not [e for e in logs if e["event"] == "gardena.kanal_zu_valve.ungemappt"]


def test_kanal_ganz_ohne_passende_zone_wird_gemeldet():
    c = _client(VALVES)
    with capture_logs() as logs:
        mapping = c.baue_kanal_zu_valve_id("dswc1", [
            (1, None, "Waldblumenhain"),
            (3, None, "Gibt es nicht"),
        ])
    assert mapping == {1: "v1"}
    warn = [e for e in logs if e["event"] == "gardena.kanal_zu_valve.ungemappt"]
    assert [w["kanaele"] for w in warn] == [[3]]


def test_tippfehler_im_ventil_name_wird_trotz_gemapptem_kanal_gemeldet():
    """Gate B3."""
    c = _client(VALVES)
    with capture_logs() as logs:
        mapping = c.baue_kanal_zu_valve_id("dswc1", [
            (2, "Bambus", "Bambuswald"),
            (2, "Bambsu", "Bambuswald Yogaraum"),
        ])
    assert mapping == {2: "v2"}
    assert [e["ventil_name"] for e in logs
            if e["event"] == "gardena.kanal_zu_valve.ventil_name_unbekannt"] == ["Bambsu"]


def test_zwei_valves_an_einem_kanal_melden_und_erstes_behalten():
    c = _client(VALVES)
    with capture_logs() as logs:
        mapping = c.baue_kanal_zu_valve_id("dswc1", [
            (2, "Bambus", "Bambuswald"),
            (2, "Waldblumenhain", "Andere"),
        ])
    assert mapping == {2: "v2"}
    assert any(e["event"] == "gardena.kanal_zu_valve.mehrdeutig" for e in logs)
