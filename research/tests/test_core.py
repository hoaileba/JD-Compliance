"""Unit checks for the deterministic parts of the ladder (no API).  python -m tests.test_core"""
from lab.aggregate import decide
from lab.data import load_policy
from lab.router import build_history, route, signals

P = load_policy("v1")
Q = lambda sec: [{"section": sec, "field": "description", "quote": "x", "start": 0, "end": 1}]
NO = {f"§{i}": "no" for i in range(1, 6)}


def test_aggregate():
    assert decide(NO, [], P) == ("ALLOWED", [])
    assert decide(NO | {"§4": "yes"}, Q("§4"), P) == ("VIOLATING", ["§4"])
    assert decide(NO | {"§4": "yes"}, [], P)[0] == "NEEDS_REVIEW"            # no quote -> never VIOLATING
    assert decide(NO | {"§5": "yes"}, Q("§5"), P)[0] == "NEEDS_REVIEW"       # §5 alone
    assert decide(NO | {"§5": "yes", "§2": "yes"}, Q("§2"), P)[0] == "VIOLATING"  # §5 combined
    assert decide(NO | {"§1": "unclear"}, Q("§1"), P)[0] == "NEEDS_REVIEW"
    v2 = load_policy("v2")                                                    # new section, no code change
    assert decide(NO | {"§6": "yes"}, Q("§6"), v2)[0] == "VIOLATING"


def test_router():
    hist = [{"fraudulent": "1", "description": "send cv to #EMAIL_aaaaaaaaaa# " + "x" * 60},
            {"fraudulent": "0", "description": "legit " + "y" * 60}]
    bad = build_history(hist)
    probe = {"description": "please mail #EMAIL_aaaaaaaaaa#"}
    assert signals(probe, bad) == ["bad_contact"]
    assert route("ALLOWED", ["bad_contact"]) == "review" and route("ALLOWED", []) == "auto"
    assert route("VIOLATING", ["bad_contact"]) == "auto"                      # router never changes a label


if __name__ == "__main__":
    test_aggregate()
    test_router()
    print("ok")
