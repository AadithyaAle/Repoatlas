"""Catalogue of lint/cleanup rules: what each one means and which standard linter enforces it.

`ruff` / `eslint` name the equivalent rule in the standard linters. They are used for two things:
honouring existing suppressions (`# noqa: F401`, `// eslint-disable-line no-eval`) and drafting a
rule that stops the pattern from coming back.
"""

from dataclasses import dataclass
from enum import StrEnum


class Severity(StrEnum):
    ERROR = "error"  # very likely a bug or a security risk
    WARNING = "warning"  # should be fixed
    INFO = "info"  # verify first: may be intentional


class Category(StrEnum):
    DEAD_CODE = "dead-code"
    UNUSED_IMPORT = "unused-import"
    RISKY = "risky-pattern"
    ASYNC = "async"
    LEAK = "leak"


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    category: Category
    severity: Severity
    hint: str  # how to fix it, one sentence
    ruff: str | None = None
    eslint: str | None = None


_C, _S = Category, Severity
RULES: dict[str, Rule] = {
    r.id: r
    for r in (
        Rule(
            "unused-import",
            _C.UNUSED_IMPORT,
            _S.WARNING,
            "Remove the import; if it is there for its side effects, mark it as intentional.",
            "F401",
            "@typescript-eslint/no-unused-vars",
        ),
        Rule(
            "unused-symbol",
            _C.DEAD_CODE,
            _S.INFO,
            "Name appears nowhere else in the indexed code: delete it unless it is public API or "
            "loaded dynamically.",
        ),
        Rule(
            "unused-file",
            _C.DEAD_CODE,
            _S.INFO,
            "No imports either way and never mentioned: delete it unless a tool or config runs it.",
        ),
        Rule(
            "unreachable-code",
            _C.DEAD_CODE,
            _S.WARNING,
            "Delete the statements after the return/raise/throw/break, or fix the control flow.",
            None,
            "no-unreachable",
        ),
        Rule(
            "bare-except",
            _C.RISKY,
            _S.WARNING,
            "Catch the specific exception; a bare except also swallows KeyboardInterrupt.",
            "E722",
        ),
        Rule(
            "swallowed-error",
            _C.RISKY,
            _S.WARNING,
            "Handle or log the error, or catch a narrower type and say why it is safe to ignore.",
            "S110",
            "no-empty",
        ),
        Rule(
            "mutable-default",
            _C.RISKY,
            _S.WARNING,
            "Default to None and create the value inside the function; the default is shared.",
            "B006",
        ),
        Rule(
            "dynamic-eval",
            _C.RISKY,
            _S.ERROR,
            "Do not execute strings: parse the data or use a lookup table.",
            "S307",
            "no-eval",
        ),
        Rule(
            "shell-injection",
            _C.RISKY,
            _S.ERROR,
            "Pass an argument list and drop shell=True.",
            "S602",
        ),
        Rule(
            "tls-verify-off",
            _C.RISKY,
            _S.ERROR,
            "Remove verify=False; pass a CA bundle if the certificate is private.",
            "S501",
        ),
        Rule(
            "request-no-timeout",
            _C.RISKY,
            _S.WARNING,
            "Pass timeout=...; requests waits forever by default.",
            "S113",
        ),
        Rule(
            "raw-html",
            _C.RISKY,
            _S.WARNING,
            "Use textContent, or sanitise the value first.",
        ),
        Rule(
            "debugger-left",
            _C.RISKY,
            _S.ERROR,
            "Remove the leftover debugger statement.",
            "T100",
            "no-debugger",
        ),
        Rule(
            "dangling-task",
            _C.ASYNC,
            _S.ERROR,
            "Keep a reference to the task; the event loop may garbage-collect it mid-run.",
            "RUF006",
        ),
        Rule(
            "blocking-in-async",
            _C.ASYNC,
            _S.ERROR,
            "Use the async equivalent (asyncio.sleep, httpx.AsyncClient) or asyncio.to_thread.",
            "ASYNC",
        ),
        Rule(
            "async-without-await",
            _C.ASYNC,
            _S.INFO,
            "Make it a plain function, unless an interface requires it to be async.",
            "RUF029",
            "require-await",
        ),
        Rule(
            "async-promise-executor",
            _C.ASYNC,
            _S.ERROR,
            "Drop the new Promise wrapper; errors thrown in an async executor are lost.",
            None,
            "no-async-promise-executor",
        ),
        Rule(
            "interval-never-cleared",
            _C.LEAK,
            _S.WARNING,
            "Keep the id returned by setInterval and call clearInterval when done.",
        ),
        Rule(
            "effect-without-cleanup",
            _C.LEAK,
            _S.WARNING,
            "Return a cleanup function that removes the listener or clears the interval.",
        ),
    )
}


def lint_rule_draft(rule: Rule, *, python: bool) -> dict[str, str]:
    """Config text that makes a linter enforce `rule`. Text only: nothing is ever written."""
    if python and rule.id == "unreachable-code":
        return {
            "tool": "mypy",
            "file": "pyproject.toml",
            "add": "[tool.mypy]\nwarn_unreachable = true",
        }
    if python and rule.ruff:
        draft = {
            "tool": "ruff",
            "file": "pyproject.toml",
            "add": f'[tool.ruff.lint]\nextend-select = ["{rule.ruff}"]',
        }
        if rule.ruff == "RUF029":
            draft["note"] = "RUF029 is a preview rule: it also needs `preview = true`."
        return draft
    if not python and rule.eslint:
        return {
            "tool": "eslint",
            "file": "eslint.config.js",
            "add": f'{{ rules: {{ "{rule.eslint}": "error" }} }}',
        }
    if rule.category is Category.DEAD_CODE:
        return {
            "tool": "vulture" if python else "knip",
            "add": "Run it in CI; baseline the existing findings first.",
        }
    return {
        "tool": "none",
        "add": "No standard rule exists. Re-run get_findings with this rule after each change.",
    }
