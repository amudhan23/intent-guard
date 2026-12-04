import pytest
import yaml

from intentguard.canonical import NonCanonicalValue, canonicalize, sha256_hex
from intentguard.policy import PolicyValidationError, load_policy, load_policy_file, policy_hash
from intentguard.testing import EXAMPLE_POLICY


def test_canonical_sorts_keys_and_strips_whitespace():
    assert canonicalize({"b": 1, "a": [1, 2, {"z": None, "y": True}]}) == b'{"a":[1,2,{"y":true,"z":null}],"b":1}'


def test_canonical_refuses_floats():
    with pytest.raises(NonCanonicalValue):
        canonicalize({"amount": 410.0})


def test_canonical_unicode_and_escapes():
    assert canonicalize({"s": "café \"q\" \n"}) == '{"s":"café \\"q\\" \\n"}'.encode("utf-8")


def test_sha256_is_stable():
    import hashlib
    assert sha256_hex({"b": 2, "a": 1}) == "sha256:" + hashlib.sha256(b'{"a":1,"b":2}').hexdigest()


def test_example_policy_loads_and_hash_ignores_formatting():
    p = load_policy_file(EXAMPLE_POLICY)
    assert p.version == 1 and "travel-bot" in p.agents
    data = yaml.safe_load(EXAMPLE_POLICY.read_text())
    reformatted = yaml.safe_dump(data, sort_keys=True, indent=4)
    assert policy_hash(load_policy(reformatted)) == policy_hash(p)


def test_defaults_applied_per_agent():
    p = load_policy_file(EXAMPLE_POLICY)
    assert p.agent("travel-bot").intents == "required"
    assert p.agent("load-test-bot").intents == "optional"
    assert p.agent("travel-bot").timezone == "America/Los_Angeles"


def _base() -> dict:
    return yaml.safe_load(EXAMPLE_POLICY.read_text())


def test_rejects_unknown_action_type():
    d = _base()
    d["agents"]["travel-bot"]["action_types"] = ["booking", "wire"]
    with pytest.raises(PolicyValidationError, match="unknown action types"):
        load_policy(yaml.safe_dump(d))


def test_rejects_unsatisfiable_approvers():
    d = _base()
    # Nobody can approve above 1,000 and travel-bot's ceiling is 1,500.
    d["approvers"] = [{"id": "a@x", "max_amount": 100000}]
    with pytest.raises(PolicyValidationError, match="can approve its per_transaction ceiling"):
        load_policy(yaml.safe_dump(d))


def test_rejects_two_approver_rule_with_one_eligible_approver():
    d = _base()
    d["approvers"] = [{"id": "cfo@x", "max_amount": None}]
    d["agents"]["travel-bot"]["per_transaction"] = 1000000  # above two_approvers_over
    with pytest.raises(PolicyValidationError, match="fewer than two eligible approvers"):
        load_policy(yaml.safe_dump(d))


def test_rejects_when_every_approver_owns_the_agent():
    d = _base()
    for a in d["approvers"]:
        a["owner_of"] = ["travel-bot"]
    with pytest.raises(PolicyValidationError, match="every approver owns agent"):
        load_policy(yaml.safe_dump(d))


def test_rejects_no_approvers():
    d = _base()
    d["approvers"] = []
    with pytest.raises(PolicyValidationError, match="no approvers"):
        load_policy(yaml.safe_dump(d))


def test_expire_to_allow_requires_ceiling():
    d = _base()
    d["defaults"]["expire_to"] = "allow"
    with pytest.raises(PolicyValidationError, match="expire_to_allow_under"):
        load_policy(yaml.safe_dump(d))


def test_rejects_unknown_keys():
    d = _base()
    d["agents"]["travel-bot"]["budgetz"] = {"daily": 1}
    with pytest.raises(PolicyValidationError):
        load_policy(yaml.safe_dump(d))


def test_eligible_approvers_by_amount():
    p = load_policy_file(EXAMPLE_POLICY)
    elig, req = p.eligible_approvers("travel-bot", 41000)
    assert req == 1 and {a.id for a in elig} == {"amudhan@acme.com", "cfo@acme.com"}
    elig, req = p.eligible_approvers("travel-bot", 600000)
    assert req == 2
