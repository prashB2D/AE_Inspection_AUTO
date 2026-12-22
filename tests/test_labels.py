"""Names of the two reports, and the action a new problem needs."""
from ae_compare.__main__ import labels_for
from ae_compare.compare import action
from ae_compare.parse import report_label


class R:
    def __init__(self, kind, day, title=""):
        self.meta = {"inspection_type": kind, "conducted": f"{day}T10:00:00", "title": title}


def test_report_label():
    assert report_label({"inspection_type": "Final Move-out Inspection"}) == "Final move-out"
    assert report_label({"inspection_type": "Half-Yearly Inspection"}) == "Half-yearly"
    assert report_label({"inspection_type": "", "title": "D1004 renewal inspection"}) == "Renewal"
    assert report_label({"inspection_type": "", "title": "D1004"}) == ""


def test_labels_are_always_different():
    assert labels_for(R("Move-in Inspection", "2025-10-05"), R("Final Move-out Inspection", "2026-12-11")) == ("Move-in", "Final move-out")
    assert labels_for(R("Move-in Inspection", "2025-10-05"), R("Move-in Inspection", "2026-12-15")) == (
        "Move-in (earlier)", "Move-in (later)")
    assert labels_for(R("", "2025-10-05"), R("", "2026-12-15")) == ("Earlier report", "Later report")


def test_action_groups():
    cases = [("Locks: Wardrobe", "Need Replacement", "", "Replace"),
             ("Are all Switches working? If not, which aren't?", "One switch needed replacement", "", "Replace"),
             ("Door and Door Lock", "Needs Repair", "stopper broken need to fix properly", "Repair / fix"),
             ("Main Door Stopper", "Broken", "", "Repair / fix"),
             ("Floor in cabinet under sink has no stains or decay", "Laminate Damage", "", "Repair / fix"),
             ("Capture current meter reading", "But not working", "", "Not working"),
             ("Chimney", "Needs Service", "Not oning", "Not working"),
             ("Exhaust Fan", "Needs Service", "", "Service"),
             ("Access Card", "Not Available", "", "Missing / not handed over"),
             ("Mention if any Drawer Keys are missing?", "Missing", "", "Missing / not handed over"),
             ("Main Door Keys Quantity", "2 keys", "", "Missing / not handed over"),
             ("Wall Painting", "Required", "", "Painting"),
             ("Door Polish/Painting", "Required", "", "Painting"),
             ("Grill Paint", "Required", "Not painted properly", "Painting"),
             ("Debris Removal", "Required", "", "Cleaning"),
             ("Cleaning", "Required", "", "Cleaning"),
             ("Is there any seepage?", "Yes", "Grouting needs", "Repair / fix"),
             ("Association Maintenance Fees", "Unpaid/Due", "", "Payment due"),
             ("NOC/Move-in/move-out charges", "Unpaid", "", "Payment due")]
    for label, answer, note, want in cases:
        assert action(label, answer, note, "quantity|number of keys|no\\. of keys") == want, label
