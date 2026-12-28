"""Ensure Node TAP v13 YAML blocks close only on a matching-indent '...' line."""
from mark_skeptic import node_observer


def _tap_with_ellipsis_line(ellipsis_line: str, *, include_close: bool = True) -> str:
    close = "  ...\n" if include_close else ""
    return (
        "TAP version 13\n"
        "# Subtest: matches html verbatim\n"
        "not ok 1 - matches html verbatim\n"
        "  ---\n"
        "  duration_ms: 0.5\n"
        "  type: 'test'\n"
        "  failureType: 'testCodeFailure'\n"
        "  error: |-\n"
        "    Expected values to be strictly equal:\n"
        f"{ellipsis_line}\n"
        "    'after ellipsis'\n"
        "  code: 'ERR_ASSERTION'\n"
        "  name: 'AssertionError'\n"
        "  operator: 'strictEqual'\n"
        f"{close}"
        "1..1\n"
        "# tests 1\n"
        "# suites 0\n"
        "# pass 0\n"
        "# fail 1\n"
        "# cancelled 0\n"
        "# skipped 0\n"
        "# todo 0\n"
        "# duration_ms 1.0\n"
    )


def test_node_diff_indented_ellipsis_does_not_close_yaml_block():
    tap = _tap_with_ellipsis_line("    ...")
    parsed = node_observer.parse_tap(tap)
    assert parsed is not None
    points, summary = parsed
    assert summary["fail"] == 1
    assert points[0].fields.get("code") == "ERR_ASSERTION"
    res = node_observer.classify_tap(1, tap)
    assert res.outcome == "assertion"


def test_less_indented_ellipsis_does_not_close_yaml_block():
    tap = _tap_with_ellipsis_line("...")
    parsed = node_observer.parse_tap(tap)
    assert parsed is not None
    points, _summary = parsed
    assert points[0].fields.get("code") == "ERR_ASSERTION"
    res = node_observer.classify_tap(1, tap)
    assert res.outcome == "assertion"


def test_only_deeper_ellipsis_without_matching_close_is_malformed():
    tap = _tap_with_ellipsis_line("    ...", include_close=False)
    assert node_observer.parse_tap(tap) is None
