"""Only findings an edit introduced are reported, wherever older ones moved to."""

import pytest

from app.engine.findings import scan
from app.engine.findings_diff import new_findings
from app.engine.pipeline import analyze_sources

BARE = "try:\n    f()\nexcept:\n    g()\n"
FETCH = "import requests\n\n\ndef load(u):\n    return requests.get(u)\n"


def _new(
    old: dict[str, str], new: dict[str, str], unscanned: frozenset[str] = frozenset()
) -> list[tuple[str, str, int]]:
    before = scan(analyze_sources(old, {}), old)
    after = scan(analyze_sources(new, {}), new)
    found = new_findings(before, after, old, new, unscanned)
    return [(f.rule.id, f.path, f.line) for f in found]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (BARE, BARE, []),
        (BARE, "x = 1\n\n" + BARE, []),  # shifted down
        (BARE, BARE + "\n\n" + BARE, [("bare-except", "a.py", 9)]),  # the added one, not the first
        (BARE, "if x:\n" + "".join(f"    {ln}\n" for ln in BARE.splitlines()), []),  # indented
        (FETCH, FETCH.replace("(u)", "(url)"), []),  # same call, line edited
        (
            FETCH,
            FETCH + "\n\ndef send(u):\n    return requests.post(u)\n",
            [("request-no-timeout", "a.py", 9)],
        ),
        ("from m import a, b\na()\n", "from m import a, b, c\na()\nc()\n", []),  # b was unused
        ("from m import a\na()\n", "from m import a, d\na()\n", [("unused-import", "a.py", 1)]),
        ("import os\nos.getcwd()\n", "import os\n", [("unused-import", "a.py", 1)]),
        (BARE, "x = 1\n", []),  # fixed
    ],
)
def test_same_file(old: str, new: str, expected: list[tuple[str, str, int]]) -> None:
    ignored = {"unused-file", "unused-symbol"}
    assert [f for f in _new({"a.py": old}, {"a.py": new}) if f[0] not in ignored] == expected


def test_new_files_renames_and_moved_code() -> None:
    assert ("bare-except", "b.py", 3) in _new(
        {"a.py": "x = 1\n"}, {"a.py": "x = 1\n", "b.py": BARE}
    )
    assert _new({"a.py": BARE}, {"b.py": BARE}) == []
    moved = {"a.py": "import b\nb.x()\n", "b.py": "x = 1\n\n" + BARE}
    assert _new({"a.py": "import b\nb.x()\n\n" + BARE, "b.py": "x = 1\n"}, moved) == []
    copied = {"a.py": "import b\nb.x()\n\n" + BARE, "b.py": "x = 1\n\n" + BARE}
    before = {**copied, "b.py": "x = 1\n"}
    assert _new(before, copied) == [("bare-except", "b.py", 5)]


def test_dead_code_left_in_an_untouched_file() -> None:
    lib = "def used():\n    pass\n\n\ndef other():\n    pass\n"
    old = {"lib.py": lib, "app.py": "from lib import used, other\nused()\nother()\n"}
    new = {**old, "app.py": "from lib import used\nused()\n"}
    assert _new(old, new) == [("unused-symbol", "lib.py", 5)]


def test_symbols_of_a_file_that_was_unused_are_not_new() -> None:
    lib = "def one():\n    pass\n\n\ndef two():\n    pass\n"
    old = {"lib.py": lib, "app.py": "x = 1\n"}
    assert _new(old, {**old, "app.py": "from lib import one\none()\n"}) == []


def test_file_that_did_not_parse_before() -> None:
    old = {"a.py": BARE + "def broken(\n"}
    new = {"a.py": BARE + "\n\n" + BARE}
    lines = [f[2] for f in _new(old, new, frozenset({"a.py"})) if f[0] == "bare-except"]
    assert lines == [9]
