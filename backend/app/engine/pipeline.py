"""Pure orchestration: source files in memory -> AnalysisResult."""

import posixpath
from dataclasses import replace

from app.engine.ast_parser import count_lines, detect_language, parse_file
from app.engine.graph_algorithms import build_graph, compute_metrics, detect_cycles
from app.engine.resolver import (
    build_resolver_config,
    is_asset_import,
    is_external,
    resolve_import_targets,
)
from app.engine.types import AnalysisResult, Edge, ImportRef, Language, ParsedFile


def analyze_sources(sources: dict[str, str], config_files: dict[str, str]) -> AnalysisResult:
    """`sources`: repo-relative path -> content of supported source files.
    `config_files`: tsconfig*/jsconfig content for alias resolution.
    Parse every file, resolve imports into edges (skipping externals, counting unresolved),
    build the graph, detect cycles, compute metrics.

    Files with unsupported extensions are ignored. Asset imports (`./styles.css`, `./logo.svg`)
    are neither edges nor counted. An import that resolves to its own file becomes a self-loop
    edge (left to `build_graph`, which keeps self-loops)."""
    languages = {path: lang for path in sources if (lang := detect_language(path)) is not None}
    all_paths = set(languages)
    config = build_resolver_config(all_paths, config_files)

    files: dict[str, ParsedFile] = {}
    edges: list[Edge] = []
    unresolved = external = 0
    for path in sorted(all_paths):
        source = sources[path]
        try:
            parsed = parse_file(path, source)
        except Exception as exc:  # one pathological file must never abort the analysis
            parsed = ParsedFile(
                path=path,
                language=languages[path],
                loc=count_lines(source),
                parse_warning=f"Parser failure: {type(exc).__name__}",
            )
        files[path] = parsed
        for ref in parsed.imports:
            targets = resolve_import_targets(path, ref, parsed.language, all_paths, config)
            if targets:
                edges.extend(Edge(path, target, ref.kind, ref.line) for target in targets)
            elif parsed.language is not Language.PYTHON and is_asset_import(ref.specifier):
                continue
            elif is_external(ref.specifier, parsed.language, config):
                external += 1
            else:
                unresolved += 1

    graph = build_graph(sorted(files), edges)
    cycles = detect_cycles(graph)
    return AnalysisResult(
        files=files,
        graph=graph,
        cycles=cycles,
        metrics=compute_metrics(graph, cycles),
        unresolved_imports=unresolved,
        external_imports=external,
    )


def imports_of_missing(
    files: dict[str, ParsedFile], config_files: dict[str, str], missing: set[str]
) -> list[tuple[str, str]]:
    """(importer, missing file) for every import in `files` that needs one of the `missing` paths.

    Each import is resolved as if the missing files were still there. One that lands on a missing
    file is broken unless it also resolves without it, as when `util.ts` became `util/index.ts`."""
    if not missing:
        return []
    present = set(files)
    before = present | missing
    config_now = build_resolver_config(present, config_files)
    config_before = build_resolver_config(before, config_files)
    broken: set[tuple[str, str]] = set()
    for path, parsed in files.items():
        for ref in parsed.imports:
            # `from pkg import a, b` can name two files, so each name is judged on its own.
            by_name = parsed.language is Language.PYTHON and ref.names
            for one in [replace(ref, names=(n,)) for n in ref.names] if by_name else [ref]:
                was = resolve_import_targets(path, one, parsed.language, before, config_before)
                gone = missing.intersection(was)
                if not gone:
                    continue
                now = resolve_import_targets(path, one, parsed.language, present, config_now)
                if not now or (by_name and _lost_submodule(one, was[0], files[now[0]])):
                    broken.update((path, target) for target in gone)
    return sorted(broken)


def _module_name(path: str) -> str:
    stem = posixpath.splitext(path)[0].removesuffix("/__init__")
    return posixpath.basename(stem)


def _lost_submodule(ref: ImportRef, was: str, now: ParsedFile) -> bool:
    """Whether `from pkg import name` meant the file `name.py` and `pkg` itself, which it falls
    back to, does not define that name."""
    name = ref.names[0]
    module = ref.specifier.rsplit(".", 1)[-1]
    if name == "*" or _module_name(was) != name or _module_name(now.path) == name != module:
        return False
    defined = {*now.functions, *now.classes, *now.exports}
    defined.update(n for r in now.imports for n in r.names)
    return name not in defined
