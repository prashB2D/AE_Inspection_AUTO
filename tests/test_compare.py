import yaml
from pathlib import Path

from ae_compare import compare as C

CFG = yaml.safe_load((Path(__file__).parents[1] / "config" / "items.yaml").read_text())
NAMES = ("move-in", "move-out")


def cls(label, first, last, colours=("", "")):
    return C.classify(label, first, last, CFG, 400, NAMES, colours)[0]


def test_unknown_answer_uses_mitti_colour():
    assert cls("Access Card", "Not Applicable", "Not Available", ("neutral", "bad")) == C.NEW


def test_dues_unpaid_is_a_new_problem():
    assert cls("Association Maintenance Fees", "Paid", "Unpaid/Due", ("good", "bad")) == C.NEW


def test_problem_words_without_colour():
    assert cls("Capture current meter reading", "0000000", "But not working") == C.NEW


def test_same_problem_in_both_is_pending():
    assert cls("Pigeon Net/Bird Net", "Present/Needs replacement", "Present/Needs replacement",
               ("bad", "bad")) == C.PENDING


def test_fixed_during_stay():
    assert cls("Corner Shelf/Utility storage", "Coating has worn away", "Good Condition", ("bad", "good")) == C.REPAIRED


def test_same_answer_different_colour_is_no_change():
    assert cls("Air Conditioner", "Not Present", "Not Present", ("bad", "warn")) == C.SAME


def test_fewer_keys_is_a_problem():
    assert cls("Main Door Keys Quantity", "2 keys", "1") == C.NEW
    assert cls("Main Door Keys Quantity", "2", "2 keys") == C.SAME


def test_plain_text_change_stays_a_change():
    assert cls("What is the paint type/quality?", "Tractor Emulsion", "Royale", ("neutral", "neutral")) == C.CHANGED


def test_seepage_yes_is_a_new_problem():
    assert cls("Is there any seepage?", "No", "Yes") == C.NEW
    assert cls("Seepage on Walls", "Not Present", "Present") == C.NEW
