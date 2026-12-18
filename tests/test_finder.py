"""Edge cases for finding a flat's inspections. Run: .venv/bin/python -m pytest tests -q"""
from ae_compare.finder import classify, parse_query, search, split_name, window_match


def rec(i, name, date, type_text="", site=""):
    return {"id": i, "name": name, "conducted": date, "type_text": type_text, "site": site, "source": "test"}


def test_spaces_dashes_slashes_all_match():
    for written in ["D1004", "D1 004", "D1-004", "D-1004", "D 1 0 0 4", "D1/004", "d1_004", "D1004moveout",
                    "Flat No. D1004", "(D1004)"]:
        assert window_match(written, "D1004"), written


def test_query_can_be_typed_any_way():
    for q in ["D1004", "d1 004", "D1-004", "D 1004", " D1/004 "]:
        assert parse_query(q) == ([], "D1004"), q
    assert parse_query("Greenbay D2 901") == (["GREENBAY"], "D2901")


def test_part_of_a_number_does_not_match():
    assert not window_match("D2901 move in", "D29")
    assert not window_match("D10045 move in", "D1004")
    assert not window_match("AD1004", "D1004")


def test_site_is_split_only_on_spaced_slash():
    assert split_name("SNN Raj Greenbay / D2 901 final moveout inspection") == ("SNN Raj Greenbay", "D2 901 final moveout inspection")
    assert split_name("D/1004 move in") == ("", "D/1004 move in")


def test_kind_from_name():
    k = lambda n: classify({"name": n})["kind"]
    assert k("D2901 move in inspection") == "move-in"
    assert k("D2 901 final moveout inspection") == "move-out"
    assert k("D1004 Final Move out inspection") == "move-out"
    assert k("D1004 Move-In") == "move-in"
    assert k("D1004 moveininspection") == "move-in"
    assert k("D1004 move inspection") == "other"          # not a move-in
    assert k("D1004 renewal inspection") == "other"
    assert k("D1004 half yearly") == "other"
    assert k("D1004") == "other"
    assert classify({"name": "D1004 final move out"})["final"]


def test_inspection_type_field_beats_the_name():
    c = classify({"name": "D1004 inspection", "type_text": "Final Move-out Inspection"})
    assert c["kind"] == "move-out" and c["final"] and c["from"] == "Inspection Type field"


D2901 = [
    rec("a", "SNN Raj Greenbay / D2901 move in inspection", "2025-10-05T16:41"),
    rec("b", "SNN Raj Greenbay / D2901 renewal inspection", "2026-04-02T11:00"),
    rec("c", "SNN Raj Greenbay / D 2901 half yearly", "2026-06-10T11:00"),
    rec("d", "SNN Raj Greenbay / D2-901 pre move out", "2026-11-28T10:00"),
    rec("e", "SNN Raj Greenbay / D2 901 final moveout inspection", "2026-12-11T12:08"),
    rec("f", "SNN Raj Greenbay / D2901 Move-In Inspection", "2026-12-15T10:00"),   # next tenant
    rec("g", "SNN Raj Greenbay / D2801 move in inspection", "2025-01-01T10:00"),   # other flat
    rec("h", "SNN Raj Greenbay / move in inspection", "2025-10-04T10:00"),         # flat left empty
    rec("i", "SNN Raj Greenbay / D2901 move in inspection", "2023-03-01T10:00"),   # older tenancy
]


def test_picks_latest_move_out_and_the_move_in_before_it():
    r = search(D2901, "D2 901")
    assert len(r["groups"]) == 1
    g = r["groups"][0]
    assert g["pair"] == {"move_in": "a", "move_out": "e"}
    notes = {x["id"]: x["note"] for x in g["rows"]}
    assert "Next tenant" in notes["f"]
    assert "Earlier move-out" in notes["d"]
    assert "During the tenancy" in notes["b"] and "During the tenancy" in notes["c"]
    assert "Older tenancy" in notes["i"]
    assert "No flat number" in notes["h"]
    assert "g" not in notes                                   # D2801 is another flat


def test_same_flat_number_in_two_sites_is_two_groups():
    recs = D2901 + [rec("x", "Rohan Vasanta / D2901 move in", "2024-01-01T10:00"),
                    rec("y", "Rohan Vasanta / D2901 move out", "2024-12-01T10:00")]
    r = search(recs, "D2901")
    assert {g["site"] for g in r["groups"]} == {"SNN Raj Greenbay", "Rohan Vasanta"}
    r = search(recs, "Vasanta D2901")
    assert [g["site"] for g in r["groups"]] == ["Rohan Vasanta"]
    assert r["groups"][0]["pair"] == {"move_in": "x", "move_out": "y"}


def test_typo_is_offered_only_when_nothing_matches_exactly():
    recs = [rec("a", "Rohan Vasanta / D104 move in", "2025-07-13T09:57"),
            rec("b", "Rohan Vasanta / D1004 Final Move out inspection", "2026-12-14T12:26")]
    r = search(recs, "D1004")
    assert [x["id"] for g in r["groups"] for x in g["rows"]] == ["b"]
    r = search(recs, "D1014")
    assert r["message"].startswith("No inspection is named exactly")


def test_no_move_out_means_no_automatic_pair():
    r = search([rec("a", "X / A101 move in", "2025-01-01T10:00")], "A101")
    assert r["groups"][0]["pair"] is None
    assert any("No move-out" in w for w in r["groups"][0]["why"])


def test_site_only_search_lists_its_flats():
    r = search(D2901, "Greenbay")
    assert {g["flat"] for g in r["groups"]} >= {"D2901", "D2801"}


def test_tenant_still_living_there_uses_the_last_tenancy_that_ended():
    recs = [rec("a", "Purva Riviera / RE909 Move-in inspection", "2021-08-17T10:00"),
            rec("b", "Purva Riviera / RE909 first move out inspection", "2022-08-29T10:00"),
            rec("c", "Purva Riviera / RE909 final moveout inspection", "2022-09-05T10:00"),
            rec("d", "Purva Riviera / RE909- move-in inspection", "2022-10-10T10:00"),
            rec("e", "Purva Riviera / RE909 first round of Moveout", "2024-03-09T10:00"),
            rec("f", "Purva Riviera / Re909 renewal inspection", "2026-12-13T10:00")]
    g = search(recs, "Purva Riviera / Re909 renewal")["groups"][0]
    assert g["pair"] == {"move_in": "a", "move_out": "c"}
    notes = {x["id"]: x["note"] for x in g["rows"]}
    assert "Not the end of the tenancy" in notes["e"]
    assert "Earlier move-out" in notes["b"]
    assert any("no final move-out yet" in w for w in g["why"])


def test_tenancy_without_a_move_in_is_not_paired_with_an_older_one():
    recs = [rec("a", "Skylark Arcadia / G06 move in", "2021-01-01T10:00"),
            rec("b", "Skylark Arcadia / G06/Final Move out inspection", "2023-07-03T10:00"),
            rec("c", "Skylark Arcadia / G06 Renewal inspection", "2024-08-13T10:00"),
            rec("d", "Skylark Arcadia / G 06 final move out inspection", "2024-11-12T10:00"),
            rec("e", "Skylark Arcadia / G06 Move in insepection", "2025-02-24T10:00"),
            rec("f", "Skylark Arcadia / G06 Renewal Inspection", "2026-12-14T10:00")]
    g = search(recs, "G06")["groups"][0]
    assert g["pair"] is None
    assert any("older tenancy" in w for w in g["why"])
