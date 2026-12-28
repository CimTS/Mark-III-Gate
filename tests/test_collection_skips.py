"""Module skips are optional only for the full-suite pytest gate."""
import json
from unittest.mock import patch

import pytest

from mark_skeptic import evidence

CMD = "python3 -m pytest -q -p no:cacheprovider"


@pytest.fixture
def suite(tmp_path):
    (tmp_path / "test_ok.py").write_text("def test_ok(): pass\n")
    (tmp_path / "test_optional.py").write_text(
        "import pytest\npytest.importorskip('_missing_optional_dependency_')\n"
    )
    return tmp_path


def test_collection_skip_requires_skip_permission(suite):
    full = evidence.observe(suite, CMD, 30, allow_skipped=True)
    assert full.outcome == "pass" and full.ok and len(full.cases) == 1
    for allow_deselected in (False, True):
        targeted = evidence.observe(suite, CMD, 30, allow_deselected=allow_deselected)
        assert targeted.rc == 0 and targeted.outcome == "incomplete" and not targeted.ok


def test_collection_skip_does_not_allow_deselection(suite):
    (suite / "test_other.py").write_text("def test_other(): pass\n")
    cmd = CMD + " -k test_ok"
    assert evidence.observe(suite, cmd, 30, allow_skipped=True).outcome == "incomplete"
    assert evidence.observe(suite, cmd, 30, allow_skipped=True, allow_deselected=True).ok


def test_collection_skip_still_requires_an_executed_case(suite):
    (suite / "test_ok.py").write_text("import pytest\ndef test_skip(): pytest.skip()\n")
    result = evidence.observe(suite, CMD, 30, allow_skipped=True)
    assert result.rc == 0 and result.outcome == "incomplete" and not result.ok


def test_collection_error_is_not_a_skip(suite):
    (suite / "test_error.py").write_text("import _missing_required_dependency_\n")
    # Keep rc=1 and a real assertion, so only the collection problem prevents red credit.
    (suite / "test_fail.py").write_text("def test_fail(): assert False\n")
    with patch.object(evidence, "_classify", wraps=evidence._classify) as classify:
        result = evidence.observe(suite, CMD + " --continue-on-collection-errors", 30,
                                  allow_skipped=True, allow_deselected=True)
    assert json.loads(classify.call_args.args[1])[1] == ["collection", "collection_skipped"]
    assert result.rc == 1 and result.outcome == "incomplete" and not result.ok
