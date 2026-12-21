"""C++ Gates of Hades source-inspection hygiene tests."""
from __future__ import annotations

from pathlib import Path

import pytest

from mark_skeptic import source_hygiene


@pytest.mark.parametrize(
    "snippet",
    [
        'std::ifstream in("src/stamina.cpp");',
        'ifstream in("../src/stamina.cpp");',
        'std::fstream f("src/stamina.hpp");',
        'FILE* fp = std::fopen("src/stamina.cpp", "r");',
        'FILE* fp = fopen("../src/stamina.cpp", "rb");',
        'int fd = open("src/stamina.cpp", O_RDONLY);',
        'std::ifstream in; in.open("src/stamina.cpp");',
        'std::ifstream in(R"(src/stamina.cpp)");',
        'std::ifstream in("/workspace/proj/src/stamina.cpp");',
    ],
)
def test_cpp_hygiene_rejects_reading_changed_production_source(tmp_path: Path, snippet: str):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "stamina.cpp").write_text("bool TryDash() { return true; }\n")
    (tmp_path / "src" / "stamina.hpp").write_text("bool TryDash();\n")
    (tmp_path / "tests" / "test_stamina.cpp").write_text(
        f'#include <fstream>\nint main() {{\n    {snippet}\n    return 0;\n}}\n'
    )
    findings = source_hygiene.check(
        tmp_path, ("src/stamina.cpp", "src/stamina.hpp", "tests/test_stamina.cpp")
    )
    assert findings == ("test hygiene: source-inspection assertion in tests/test_stamina.cpp:3",)


def test_cpp_hygiene_allows_behavioral_tests_fixtures_and_comments(tmp_path: Path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "stamina.cpp").write_text("bool TryDash() { return true; }\n")
    (tmp_path / "tests" / "test_stamina.cpp").write_text(
        """#include "stamina.hpp"
#include <fstream>
int main() {
    // std::ifstream in("src/stamina.cpp");
    /* fopen("src/stamina.cpp", "r"); */
    std::ifstream fixture("tests/fixtures/level.json");
    FILE* data = fopen("data/expected.csv", "r");
    return TryDash() ? 0 : 1;
}
"""
    )
    findings = source_hygiene.check(tmp_path, ("src/stamina.cpp", "tests/test_stamina.cpp"))
    assert findings == ()
