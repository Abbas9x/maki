"""Toolchain smoke tests: prove pytest, Hypothesis and pytest-timeout actually execute."""
from hypothesis import given
from hypothesis import strategies as st


def fail_closed_gate(policy_result: object) -> bool:
    """Reference fail-closed gate: only an explicit True allows; anything else (None, error) denies."""
    return policy_result is True


@given(st.one_of(st.none(), st.booleans(), st.integers(), st.text(), st.just(Exception("boom"))))
def test_gate_only_allows_explicit_true(value: object) -> None:
    assert fail_closed_gate(value) is (value is True)
