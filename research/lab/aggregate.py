"""Code aggregator: the label is derived from per-section checks by rules declared IN THE POLICY, not by the LLM.

Each policy section declares `on_match`: the label it produces when it is decided "yes".
  - a section with on_match VIOLATING decided "yes" AND backed by a verbatim quote -> VIOLATING
  - otherwise any "yes" or "unclear"                                              -> NEEDS_REVIEW
  - otherwise                                                                     -> ALLOWED
"§5 alone -> NEEDS_REVIEW, VIOLATING when combined" follows from §5 having on_match NEEDS_REVIEW:
the combination is VIOLATING because the OTHER section is. Changing the decision logic = editing the policy JSON.
"""


def decide(checks: dict[str, str], spans: list[dict], policy: dict) -> tuple[str, list[str]]:
    """Returns (label, policy_sections). `spans` are validated quotes ({"section": ...})."""
    quoted = {s["section"] for s in spans}
    fired = [s for s in policy["sections"] if checks.get(s["id"]) in ("yes", "unclear")]
    violating = [s["id"] for s in fired
                 if checks.get(s["id"]) == "yes" and s.get("on_match") == "VIOLATING" and s["id"] in quoted]
    if violating:
        return "VIOLATING", [s["id"] for s in fired]
    if fired:
        return "NEEDS_REVIEW", [s["id"] for s in fired]
    return "ALLOWED", []
