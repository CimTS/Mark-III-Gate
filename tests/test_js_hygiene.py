"""Source assertions against changed JS/TS modules, independent of the test runner."""

from __future__ import annotations

import pytest

from mark_skeptic import cli


def findings(work, test, text, production):
    for path, source in ((test, text), (production, "export const answer = 42;")):
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(source)
    assert hasattr(cli, "source_hygiene")
    return cli.source_hygiene.check(work, (production, test))


@pytest.mark.parametrize(
    "ext, text, line",
    [
        ("js", 'const src = fs.readFileSync("src/app.js", "utf8");\nassert.ok(src.includes("answer ="));', 2),
        (
            "mjs",
            (
                "const data = readFileSync(new URL('../src/app.mjs', import.meta.url), 'utf8');\n"
                "assert.match(data, /answer/);"
            ),
            2,
        ),
        (
            "ts",
            ("const src = await fs.promises.readFile('../src/app.ts', 'utf8');\nexpect(src).not.toContain('private');"),
            2,
        ),
        ("js", "fs.readFile('src/app.js', 'utf8', (err, text) => {\n  assert(!text.includes('oops'));\n});", 2),
        ("js", "const src = fs.readFileSync('src/app.js').toString();\nassert(src.includes('x'));", 2),
        ("js", "fs.readFile('src/app.js', function(err, body) { assert(body.includes('x')); });", 1),
        ("js", "assert(readFileSync('src/app.js', 'utf8').includes('answer'));", 1),
        (
            "ts",
            (
                "const text = readFileSync(path.join(__dirname, '..', 'src', 'app.ts'), 'utf8');\n"
                "expect(text).toMatch(/answer/);"
            ),
            2,
        ),
        (
            "js",
            (
                "const src = readFileSync('src/app.js', 'utf8');\n"
                "test('source', () => {\n  assert.strictEqual(src.includes('token'), true);\n});"
            ),
            3,
        ),
    ],
)
def test_assertions_on_changed_javascript(tmp_path, ext, text, line):
    test = f"tests/app.test.{ext}"
    assert findings(tmp_path, test, text, f"src/app.{ext}") == (
        f"test hygiene: source-inspection assertion in {test}:{line}",
    )


@pytest.mark.parametrize(
    "text",
    [
        "const src = readFileSync('src/unchanged.js'); assert(src.includes('token'));",
        "const src = readFileSync('fixtures/app.js'); assert(src.includes('token'));",
        "const src = readFileSync('src/app.js'); assert(body.includes('token'));",
        "const src = readFileSync('src/app.js'); assert(hash(src).includes('abc'));",
        "const src = readFileSync('src/app.js'); assert.equal(sha256(src), 'abc');",
        "const src = readFileSync('src/app.js'); /* assert(src.includes('token')); */",
        "// const src = readFileSync('src/app.js');\nassert(src.includes('token'));",
        "const example = `const src = readFileSync('src/app.js'); assert(src.includes('token'));`;",
        "let src = readFileSync('src/app.js'); src = getBody(); expect(src).toContain('token');",
        (
            "test('a', () => { const src = readFileSync('src/app.js'); });\n"
            "test('b', () => { const src = getBody(); assert(src.includes('token')); });"
        ),
        "const src = readFileSync('src/app.js'); assert.ok(src, 'source must exist');",
        "const src = readFileSync('src/app.js'); assert(src, 'source must exist');",
        "const src = readFileSync('src/app.js', 'utf8').split('\\n').map(hash); assert(src.includes('abc'));",
        "const src = readFileSync('src/app.js'); assert(src.length > 0);",
        "const src = readFileSync('src/app.js'); src.includes('token');",
    ],
)
def test_unrelated_javascript(tmp_path, text):
    assert findings(tmp_path, "tests/app.test.js", text, "src/app.js") == ()
