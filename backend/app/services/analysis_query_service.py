"""Read-side queries over a COMPLETED analysis: graph, file content and blast radius.

The graph of a big repo is ~1.5 MB of JSON. A completed analysis never changes (a forced re-run
bumps `finished_at`), so the serialized and gzipped envelope is cached per analysis and served
with an ETag: repeat loads skip the two large queries, ORM hydration, validation and gzip, and
browsers revalidate with a 304 instead of downloading it again.
"""

import gzip
import uuid

from pydantic_core import to_json
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.models import EdgeRow, FileNode
from app.engine.graph_algorithms import blast_radius, risk_level
from app.schemas.atlas import BlastRadiusOut, FileContentOut
from app.services import graph_service, serializers

_GZIP_LEVEL = 6  # ~same ratio as 9 on JSON at a third of the CPU


async def get_graph_payload(db: AsyncSession, analysis_id: uuid.UUID) -> graph_service.GraphPayload:
    """Serialized graph envelope for a COMPLETED analysis (cached; see module docstring)."""
    analysis = await graph_service.get_completed_analysis(db, analysis_id)
    stamp = analysis.finished_at.timestamp() if analysis.finished_at else 0
    etag = f'W/"graph-{analysis.id}-{stamp:.6f}"'
    cached = graph_service.cached_graph_payload(analysis_id, etag)
    if cached is not None:
        return cached

    # Plain column tuples: no ORM identity map / attribute instrumentation for ~10k rows.
    node_rows = await db.execute(
        select(
            FileNode.path,
            FileNode.language,
            FileNode.loc,
            FileNode.in_degree,
            FileNode.out_degree,
            FileNode.role,
            FileNode.pagerank,
            FileNode.is_circular,
            FileNode.scc_id,
            FileNode.parse_warning,
            FileNode.exports,
            FileNode.functions,
            FileNode.classes,
        )
        .where(FileNode.analysis_id == analysis_id)
        .order_by(FileNode.path)
    )
    edge_rows = await db.execute(
        select(
            EdgeRow.source_path,
            EdgeRow.target_path,
            EdgeRow.kind,
            EdgeRow.line,
            EdgeRow.is_circular,
        )
        .where(EdgeRow.analysis_id == analysis_id)
        .order_by(EdgeRow.source_path, EdgeRow.target_path)
    )
    # Same field names/order as GraphNodeOut / GraphEdgeOut (asserted by the API tests).
    envelope = {
        "success": True,
        "data": {
            "analysis_id": str(analysis.id),
            "commit_sha": analysis.commit_sha,
            "nodes": [
                {
                    "path": r[0],
                    "language": r[1],
                    "loc": r[2],
                    "in_degree": r[3],
                    "out_degree": r[4],
                    "role": r[5],
                    "pagerank": r[6],
                    "is_circular": r[7],
                    "scc_id": r[8],
                    "parse_warning": r[9],
                    "exports": r[10],
                    "functions": r[11],
                    "classes": r[12],
                }
                for r in node_rows
            ],
            "edges": [
                {"source": s, "target": t, "kind": k, "line": line, "is_circular": c}
                for s, t, k, line, c in edge_rows
            ],
            "cycles": analysis.cycles or [],
        },
        "error": None,
    }
    raw = to_json(envelope)
    payload = graph_service.GraphPayload(
        etag=etag, raw=raw, gzipped=gzip.compress(raw, _GZIP_LEVEL, mtime=0)
    )
    graph_service.cache_graph_payload(analysis_id, payload)
    return payload


async def get_file(db: AsyncSession, analysis_id: uuid.UUID, path: str) -> FileContentOut:
    analysis = await graph_service.get_completed_analysis(db, analysis_id)
    node = await graph_service.get_file_node(db, analysis_id, path)
    repo = analysis.repository
    return FileContentOut(
        path=node.path,
        language=node.language,
        commit_sha=analysis.commit_sha,
        content=node.content,
        loc=node.loc,
        html_url=serializers.file_permalink(repo.owner, repo.name, analysis.commit_sha, node.path),
    )


async def get_blast_radius(db: AsyncSession, analysis_id: uuid.UUID, path: str) -> BlastRadiusOut:
    await graph_service.get_completed_analysis(db, analysis_id)
    graph = await graph_service.load_graph(db, analysis_id)
    if path not in graph.reverse_adjacency:
        raise AppError(
            ErrorCode.FILE_NOT_IN_SNAPSHOT,
            f"'{path}' is not part of this analysis",
            details={"path": path},
        )
    result = blast_radius(graph, path)
    return BlastRadiusOut(
        target=result.target,
        direct_dependents=result.direct_dependents,
        transitive_dependents=result.transitive_dependents,
        depth_by_path=result.depth_by_path,
        max_depth=result.max_depth,
        impact_percentage=result.impact_percentage,
        risk_score=result.risk_score,
        risk_level=risk_level(result.risk_score),
        total_files=len(graph.nodes),
    )
