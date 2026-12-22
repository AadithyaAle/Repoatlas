"""Stack traces: frame order, path mapping and enclosing functions."""

import time

import pytest

from app.engine.stacktrace import Frame, PathMatcher, parse_trace, symbol_at

PYTHON = """\
Traceback (most recent call last):
  File "/srv/app/main.py", line 9, in <module>
    run()
  File "/srv/app/pkg/core.py", line 4, in helper
    return d["k"]
KeyError: 'k'
"""
NODE = """\
/srv/web/src/util.ts:3
TypeError: Cannot read properties of undefined (reading 'id')
    at Store.save (/srv/web/src/util.ts:3:12)
    at async run (file:///srv/web/src/app.ts:8:1)
    at /srv/web/src/anon.ts:2:5
    at node:internal/main:1:1
"""


def test_python_frames_are_innermost_first() -> None:
    trace = parse_trace(PYTHON)
    assert (trace.error, trace.message) == ("KeyError", "'k'")
    assert trace.frames == [
        Frame("/srv/app/pkg/core.py", 4, "helper"),
        Frame("/srv/app/main.py", 9),
    ]


def test_chained_python_error_reports_the_one_that_escaped() -> None:
    text = PYTHON + "\nDuring handling of the above exception, another exception occurred:\n\n"
    text += (
        'Traceback (most recent call last):\n  File "b.py", line 2, in g\n    x\nValueError: bad\n'
    )
    trace = parse_trace(text)
    assert trace.error == "ValueError"
    assert trace.frames[0] == Frame("b.py", 2, "g")


def test_node_frames() -> None:
    trace = parse_trace(NODE)
    assert trace.error == "TypeError"
    assert [(f.path, f.line, f.function) for f in trace.frames][1:4] == [
        ("/srv/web/src/util.ts", 3, "Store.save"),
        ("/srv/web/src/app.ts", 8, "run"),
        ("/srv/web/src/anon.ts", 2, None),
    ]


@pytest.mark.parametrize(
    ("line", "path", "number"),
    [
        ("    at X (webpack-internal:///(rsc)/./src/app/page.tsx:12:7)", "src/app/page.tsx", 12),
        ("    at X (/w/src/(group)/[id]/page.tsx:12:7)", "/w/src/(group)/[id]/page.tsx", 12),
        ("render@http://localhost:3000/src/a.js?v=1:5:9", "src/a.js", 5),
        ("src/a.ts(12,5): error TS2304: Cannot find name 'x'.", "src/a.ts", 12),
        ("tests/test_a.py:7: AssertionError", "tests/test_a.py", 7),
        ("src/a.c:7:3: error: expected ';'", "src/a.c", 7),
        ("    at f (C:\\repo\\src\\a.ts:7:3)", "C:/repo/src/a.ts", 7),
    ],
)
def test_other_formats(line: str, path: str, number: int) -> None:
    frame = parse_trace(line).frames[0]
    assert (frame.path, frame.line) == (path, number)


def test_hostile_input_is_fast() -> None:
    started = time.perf_counter()
    for text in ("a." * 200_000, "at (" * 100_000, "a/" * 500 + "\n" + "A" * 50_000, "@:" * 90_000):
        parse_trace(text)
    assert time.perf_counter() - started < 2


def test_paths_from_elsewhere_are_matched_by_suffix() -> None:
    matcher = PathMatcher(
        ["main.py", "backend/app/core.py", "web/app/core.py", "backend/x/util.py"]
    )
    assert matcher.match("/repo/backend/app/core.py", "/repo") == ["backend/app/core.py"]
    assert matcher.match("/srv/x/util.py", "/repo") == ["backend/x/util.py"]
    assert matcher.match("/srv/main.py", "/repo") == ["main.py"]
    assert matcher.match("/srv/app/core.py", "/repo") == ["backend/app/core.py", "web/app/core.py"]
    assert matcher.match("/srv/other/util.py", "/repo") == []
    assert matcher.match("/usr/lib/python3.12/main.py", "/repo") == []
    assert matcher.match("/repo/.venv/lib/python3.12/site-packages/x/util.py", "/repo") == []


def test_symbol_at() -> None:
    python = "class Store:\n    def save(self):\n        if x:\n            y()\n\n\nz()\n"
    assert symbol_at("a.py", python, 4) == "Store.save"
    assert symbol_at("a.py", python, 7) is None
    js = "class A {\n  m() {\n    f();\n  }\n}\nconst g = () => {\n  h();\n};\n"
    assert symbol_at("a.ts", js, 3) == "A.m"
    assert symbol_at("a.ts", js, 7) == "g"
