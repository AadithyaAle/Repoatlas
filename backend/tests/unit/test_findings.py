"""Lint and cleanup detectors: what they report and, as important, what they leave alone."""

import pytest

from app.engine.findings import ScanCache, scan
from app.engine.lint_rules import RULES, lint_rule_draft
from app.engine.pipeline import analyze_sources


def _scan(sources: dict[str, str]) -> set[tuple[str, str, int]]:
    return {(f.rule.id, f.path, f.line) for f in scan(analyze_sources(sources, {}), sources)}


def _rules(path: str, source: str) -> list[tuple[str, int]]:
    """Per-file findings only: whole-repository dead code needs more than one file."""
    return sorted(
        (rule, line)
        for rule, _, line in _scan({path: source})
        if rule not in {"unused-file", "unused-symbol"}
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import os\nimport sys\nprint(sys)\n", [("unused-import", 1)]),
        ("from a import (\n    b,\n    c,\n)\nb()\n", [("unused-import", 3)]),
        ("try:\n    f()\nexcept:\n    g()\n", [("bare-except", 3)]),
        ("try:\n    f()\nexcept Exception:\n    pass\n", [("swallowed-error", 3)]),
        ("def f(a=[]):\n    return a\n", [("mutable-default", 1)]),
        ("def f():\n    return 1\n    g()\n", [("unreachable-code", 3)]),
        ("eval(x)\n", [("dynamic-eval", 1)]),
        ("breakpoint()\n", [("debugger-left", 1)]),
        ("import subprocess\nsubprocess.run(cmd, shell=True)\n", [("shell-injection", 2)]),
        ("import requests\nrequests.get(u)\n", [("request-no-timeout", 2)]),
        ("import httpx\nhttpx.get(u, verify=False)\n", [("tls-verify-off", 2)]),
        (
            "import asyncio\nasync def f():\n    asyncio.create_task(g())\n    await h()\n",
            [("dangling-task", 3)],
        ),
        (
            "import time\nasync def f():\n    time.sleep(1)\n    await h()\n",
            [("blocking-in-async", 3)],
        ),
        ("async def f():\n    x = 1\n    return x\n", [("async-without-await", 1)]),
    ],
)
def test_python_findings(source: str, expected: list[tuple[str, int]]) -> None:
    assert _rules("pkg/a.py", source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "from __future__ import annotations\n",
        "import os\n__all__ = ['os']\n",
        "from a import B\ndef f(x: 'B') -> None: ...\n",
        "try:\n    import fast\nexcept ImportError:\n    fast = None\n",
        "import a.b\na.b.c()\n",
        "from a import b as b\n",
        "import os  # noqa: F401\n",
        "# repoatlas-ignore: unused-import\nimport os\n",
        "try:\n    f()\nexcept:\n    raise\n",
        "try:\n    f()\nexcept KeyError:\n    pass\n",
        "try:\n    f()\nexcept Exception:  # noqa: BLE001\n    pass\n",
        "def f():\n    return\n    yield\n",
        "eval('1 + 1')\n",
        "import subprocess\nsubprocess.run('ls | wc', shell=True)\n",
        "import requests\nrequests.get(u, **options)\n",
        "import asyncio\ntask = asyncio.create_task(g())\n",
        "import time\nasync def f():\n    def g():\n        time.sleep(1)\n    await h(g)\n",
        "async def f():\n    async with a:\n        pass\n",
        "async def f():\n    return [x async for x in y]\n",
        "class A:\n    async def f(self):\n        return 1\n",
        "@app.get('/')\nasync def f():\n    return 1\n",
        "def broken(:\n",
    ],
)
def test_python_code_that_is_fine(source: str) -> None:
    assert _rules("pkg/a.py", source) == []


def test_noqa_for_another_rule_does_not_hide_a_finding() -> None:
    assert _rules("pkg/a.py", "import os  # noqa: E402\n") == [("unused-import", 1)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import a, { b as c, d } from 'x';\na(d);\n", [("unused-import", 1)]),
        ("try { f() } catch (e) {}\n", [("swallowed-error", 1)]),
        ("function f() {\n  return 1;\n  g();\n}\n", [("unreachable-code", 3)]),
        ("debugger;\n", [("debugger-left", 1)]),
        ("eval(x);\nnew Function(y);\n", [("dynamic-eval", 1), ("dynamic-eval", 2)]),
        ("new Promise(async (r) => { r(await f()) });\n", [("async-promise-executor", 1)]),
        ("setInterval(f, 10);\n", [("interval-never-cleared", 1)]),
        ("el.innerHTML = v;\n", [("raw-html", 1)]),
        ("const f = async () => { g(); };\n", [("async-without-await", 1)]),
        (
            "useEffect(() => { window.addEventListener('x', f); }, []);\n",
            [("effect-without-cleanup", 1)],
        ),
    ],
)
def test_js_findings(source: str, expected: list[tuple[str, int]]) -> None:
    assert _rules("src/a.tsx", source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "import type { A } from 'x';\nlet a: A;\n",
        "import React from 'react';\nexport const X = () => <div />;\n",
        "import { Foo } from 'x';\nexport const X = () => <Foo.Bar />;\n",
        "import { a } from 'x';\nexport { a };\n",
        "import { a } from 'x';\nf({ a });\n",
        "import './styles.css';\n",
        "import { a } from 'x'; // eslint-disable-line\n",
        "try { f() } catch { /* best effort */ }\n",
        "function f() {\n  return g();\n  function g() {}\n}\n",
        "switch (a) {\n  case 1:\n    return 2;\n  case 2:\n    f();\n}\n",
        "const id = setInterval(f, 10);\n",
        "el.innerHTML = '';\nel.innerHTML = `<b>x</b>`;\n",
        "const f = async () => { for await (const a of b) {} };\n",
        "useEffect(() => { on.addEventListener('x', f); return () => off(); }, []);\n",
        "useEffect(() => { on.addEventListener('x', f, { signal }); }, []);\n",
    ],
)
def test_js_code_that_is_fine(source: str) -> None:
    assert _rules("src/a.tsx", source) == []


def test_dead_code_needs_no_other_mention() -> None:
    sources = {
        "app/main.py": "from app.lib import used\n\nused()\n",
        "app/lib.py": (
            "def used(): ...\n\n\ndef dead(): ...\n\n\ndef by_name(): ...\n\n\n"
            "@register\ndef hooked(): ...\n\n\nREGISTRY = ['by_name']\n"
        ),
        "app/orphan.py": "X = 1\n",
        "app/script.py": "if __name__ == '__main__':\n    print(1)\n",
        "migrations/0001_init.py": "def upgrade(): ...\n",
        "src/lib.ts": "export const alive = 1;\nexport const gone = 2;\n",
        "src/app.ts": "import { alive } from './lib';\nalive;\n",
        "src/page.tsx": "export const metadata = {};\n",
    }
    assert _scan(sources) == {
        ("unused-symbol", "app/lib.py", 4),
        ("unused-file", "app/orphan.py", 1),
        ("unused-symbol", "src/lib.ts", 2),
    }


def test_import_kept_for_another_module_is_used() -> None:
    sources = {
        "app/a.py": "from app.b import thing\n",
        "app/b.py": "def thing(): ...\n",
        "app/c.py": "from app.a import thing\n\nthing()\n",
    }
    assert _scan(sources) == set()


def test_cached_scan_matches_a_fresh_one() -> None:
    cache: ScanCache = {}
    sources = {"a.py": "import os\n", "b.py": "import sys\n"}
    scan(analyze_sources(sources, {}), sources, cache)
    untouched = cache["b.py"]
    edited = {"a.py": "import os\nimport re\n", "b.py": sources["b.py"]}
    result = analyze_sources(edited, {})
    assert scan(result, edited, cache) == scan(result, edited)
    assert cache["b.py"] is untouched
    del edited["b.py"]
    scan(analyze_sources(edited, {}), edited, cache)
    assert set(cache) == {"a.py"}


def test_every_rule_has_a_draft_for_both_languages() -> None:
    for rule in RULES.values():
        for python in (True, False):
            assert lint_rule_draft(rule, python=python)["add"]
