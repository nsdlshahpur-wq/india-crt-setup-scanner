"""Tests for the approved CRT -> Entry timeframe mapping."""
from mtf_analysis import CRT_SPECS, ENTRY_SPECS, PAIR_SPECS


def test_all_five_approved_crt_entry_pairs_are_configured():
    assert [(x["CRT"], x["ENTRY"]) for x in PAIR_SPECS] == [
        ("Monthly", "Daily"),
        ("Weekly", "4H"),
        ("Daily", "30M"),
        ("4H", "5M"),
        ("1H", "5M"),
    ]
    assert CRT_SPECS == PAIR_SPECS


def test_each_mapped_entry_timeframe_has_a_data_source():
    assert set(ENTRY_SPECS) == {"Daily", "4H", "30M", "5M"}
    assert ENTRY_SPECS["Daily"]["interval"] == "1d"
    assert ENTRY_SPECS["4H"]["resample"] == "4h"
    assert ENTRY_SPECS["30M"]["interval"] == "30m"
    assert ENTRY_SPECS["5M"]["interval"] == "5m"


def test_each_pair_has_crt_interval_and_duration():
    for spec in CRT_SPECS:
        assert "interval" in spec
        assert "duration" in spec
        assert spec["ENTRY"] in ENTRY_SPECS
