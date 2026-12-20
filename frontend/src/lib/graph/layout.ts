/**
 * Pure graph helpers for the dependency-graph workspace: dagre layout, folder colouring and
 * client-side filtering. No React / DOM here so everything is unit-testable.
 */
import { Graph as DagreGraph, layout as dagreLayout } from "@dagrejs/dagre";
import type { EdgeLabel, GraphLabel, NodeLabel } from "@dagrejs/dagre";

import type { FileRole, Graph, GraphNode, Language } from "@/lib/api/types";

// ---------------------------------------------------------------------------
// Layout
// ---------------------------------------------------------------------------

export type LayoutDirection = "LR" | "TB";

/** Rendered size of a file node (kept in sync with `file-node.tsx`). */
export const NODE_WIDTH = 240;
export const NODE_HEIGHT = 76;

/**
 * dagre is used up to this many connected nodes / edges (~100 ms at the limit). Above it,
 * dagre's crossing minimisation over long-edge dummy nodes explodes (gemini-cli: 1,500 files /
 * 6,000 imports took ~48 s on the main thread), so `fastLayered` takes over: same layered
 * shape, a few milliseconds.
 */
export const DAGRE_MAX_NODES = 200;
export const DAGRE_MAX_EDGES = 400;

const SPACING: Record<LayoutDirection, { nodesep: number; ranksep: number }> = {
  LR: { nodesep: 28, ranksep: 110 },
  TB: { nodesep: 40, ranksep: 90 },
};

/** Gap between disconnected (grid-placed) nodes and the main graph. */
const GRID_GAP_X = 24;
const GRID_GAP_Y = 24;
const GRID_OFFSET = 120;

export type XYPosition = { x: number; y: number };

export type LayoutResult = {
  /** Top-left corner of each node (React Flow coordinates). */
  positions: Record<string, XYPosition>;
  width: number;
  height: number;
};

export type LayoutOptions = { direction: LayoutDirection };

type LayoutNode = Pick<GraphNode, "path">;
type LayoutEdge = { source: string; target: string };

function compareStrings(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * Deterministic layered layout. Nodes are inserted in path order and edges in (source, target)
 * order so identical input always yields identical positions. Nodes without any edge to another
 * laid-out node are packed into a grid below the layered graph instead of forming one huge rank.
 * Edges that reference unknown nodes and self-loops are ignored.
 */
export function layoutGraph(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  options: LayoutOptions,
): LayoutResult {
  const paths = Array.from(new Set(nodes.map((n) => n.path))).sort(compareStrings);
  const known = new Set(paths);

  const edgeKeys = new Set<string>();
  const uniqueEdges: LayoutEdge[] = [];
  for (const edge of edges) {
    if (edge.source === edge.target) continue;
    if (!known.has(edge.source) || !known.has(edge.target)) continue;
    const key = `${edge.source}\u0000${edge.target}`;
    if (edgeKeys.has(key)) continue;
    edgeKeys.add(key);
    uniqueEdges.push({ source: edge.source, target: edge.target });
  }
  uniqueEdges.sort((a, b) => compareStrings(a.source, b.source) || compareStrings(a.target, b.target));

  const connected = new Set<string>();
  for (const edge of uniqueEdges) {
    connected.add(edge.source);
    connected.add(edge.target);
  }

  const positions: Record<string, XYPosition> = {};
  let width = 0;
  let height = 0;

  const connectedPaths = paths.filter((p) => connected.has(p));
  const useDagre = connectedPaths.length <= DAGRE_MAX_NODES && uniqueEdges.length <= DAGRE_MAX_EDGES;
  if (connectedPaths.length > 0 && !useDagre) {
    const spacing = SPACING[options.direction];
    const centres = fastLayered(connectedPaths, uniqueEdges, options.direction, spacing);
    for (const path of connectedPaths) {
      const c = centres.get(path) ?? { x: 0, y: 0 };
      const x = Math.round(c.x - NODE_WIDTH / 2);
      const y = Math.round(c.y - NODE_HEIGHT / 2);
      positions[path] = { x, y };
      width = Math.max(width, x + NODE_WIDTH);
      height = Math.max(height, y + NODE_HEIGHT);
    }
  } else if (connectedPaths.length > 0) {
    const g = new DagreGraph<GraphLabel, NodeLabel, EdgeLabel>({ multigraph: false, compound: false });
    const spacing = SPACING[options.direction];
    g.setGraph({
      rankdir: options.direction,
      nodesep: spacing.nodesep,
      ranksep: spacing.ranksep,
      marginx: 0,
      marginy: 0,
      ranker: "network-simplex",
    });
    g.setDefaultEdgeLabel(() => ({}));
    for (const path of connectedPaths) {
      g.setNode(path, { width: NODE_WIDTH, height: NODE_HEIGHT });
    }
    for (const edge of uniqueEdges) {
      g.setEdge(edge.source, edge.target, {});
    }
    dagreLayout(g);

    for (const path of connectedPaths) {
      const label = g.node(path);
      // dagre reports node centres; React Flow positions are top-left corners.
      const x = Math.round((label.x ?? 0) - NODE_WIDTH / 2);
      const y = Math.round((label.y ?? 0) - NODE_HEIGHT / 2);
      positions[path] = { x, y };
      width = Math.max(width, x + NODE_WIDTH);
      height = Math.max(height, y + NODE_HEIGHT);
    }
  }

  const loose = paths.filter((p) => !connected.has(p));
  if (loose.length > 0) {
    const cellW = NODE_WIDTH + GRID_GAP_X;
    const cellH = NODE_HEIGHT + GRID_GAP_Y;
    const columns =
      connectedPaths.length > 0
        ? clamp(Math.floor(width / cellW), 4, 40)
        : clamp(Math.ceil(Math.sqrt(loose.length * 2)), 1, 40);
    const originY = connectedPaths.length > 0 ? height + GRID_OFFSET : 0;
    loose.forEach((path, index) => {
      const x = (index % columns) * cellW;
      const y = originY + Math.floor(index / columns) * cellH;
      positions[path] = { x, y };
      width = Math.max(width, x + NODE_WIDTH);
      height = Math.max(height, y + NODE_HEIGHT);
    });
  }

  return { positions, width, height };
}

/**
 * Linear-time layered layout for big graphs (Sugiyama-style without dummy nodes):
 * 1. break cycles by dropping DFS back edges (only for ranking),
 * 2. longest-path ranks (importer before imported, like dagre),
 * 3. order each rank by folder then path, refined by a few barycenter sweeps,
 * 4. place nodes at their neighbours' mean cross-axis position, then push overlaps apart.
 * React Flow draws edges straight between nodes, so long edges need no dummy nodes.
 * Deterministic for a given (sorted) input. Returns node centres.
 */
function fastLayered(
  paths: readonly string[],
  edges: readonly LayoutEdge[],
  direction: LayoutDirection,
  spacing: { nodesep: number; ranksep: number },
): Map<string, XYPosition> {
  const n = paths.length;
  const id = new Map<string, number>();
  paths.forEach((p, i) => id.set(p, i));
  const out: number[][] = Array.from({ length: n }, () => []);
  const inc: number[][] = Array.from({ length: n }, () => []);
  for (const e of edges) {
    const s = id.get(e.source);
    const t = id.get(e.target);
    if (s === undefined || t === undefined) continue;
    out[s]!.push(t);
    inc[t]!.push(s);
  }

  // 1. Back edges via iterative DFS (0 = new, 1 = on stack, 2 = done).
  const state = new Uint8Array(n);
  const back = new Set<number>(); // encoded s * n + t
  for (let root = 0; root < n; root++) {
    if (state[root] !== 0) continue;
    const stack: [number, number][] = [[root, 0]];
    state[root] = 1;
    while (stack.length > 0) {
      const top = stack[stack.length - 1]!;
      const [v, i] = top;
      const targets = out[v]!;
      if (i < targets.length) {
        top[1] = i + 1;
        const w = targets[i]!;
        if (state[w] === 0) {
          state[w] = 1;
          stack.push([w, 0]);
        } else if (state[w] === 1) {
          back.add(v * n + w);
        }
      } else {
        state[v] = 2;
        stack.pop();
      }
    }
  }

  // 2. Longest-path ranks over the DAG (Kahn's algorithm).
  const indeg = new Int32Array(n);
  for (let s = 0; s < n; s++) for (const t of out[s]!) if (!back.has(s * n + t)) indeg[t]!++;
  const rank = new Int32Array(n);
  const queue: number[] = [];
  for (let v = 0; v < n; v++) if (indeg[v] === 0) queue.push(v);
  for (let head = 0; head < queue.length; head++) {
    const s = queue[head]!;
    for (const t of out[s]!) {
      if (back.has(s * n + t)) continue;
      if (rank[s]! + 1 > rank[t]!) rank[t] = rank[s]! + 1;
      if (--indeg[t]! === 0) queue.push(t);
    }
  }
  // Pull sources towards what they import so entry points don't all pile up in rank 0.
  for (let k = queue.length - 1; k >= 0; k--) {
    const v = queue[k]!;
    if (inc[v]!.length > 0 || out[v]!.length === 0) continue;
    let min = Infinity;
    for (const t of out[v]!) if (!back.has(v * n + t)) min = Math.min(min, rank[t]!);
    if (Number.isFinite(min) && min - 1 > rank[v]!) rank[v] = min - 1;
  }

  // 3. Order within ranks.
  let maxRank = 0;
  for (let v = 0; v < n; v++) maxRank = Math.max(maxRank, rank[v]!);
  const layers: number[][] = Array.from({ length: maxRank + 1 }, () => []);
  const folderKey = paths.map((p) => topLevelFolder(p));
  const initial = Array.from({ length: n }, (_, v) => v).sort(
    (a, b) => compareStrings(folderKey[a]!, folderKey[b]!) || a - b,
  );
  for (const v of initial) layers[rank[v]!]!.push(v);
  const pos = new Float64Array(n);
  const setPositions = () => {
    for (const layer of layers) layer.forEach((v, i) => (pos[v] = layer.length > 1 ? i / (layer.length - 1) : 0.5));
  };
  setPositions();
  const sweep = (neighbours: number[][]) => {
    for (const layer of layers) {
      const bary = new Map<number, number>();
      for (const v of layer) {
        const list = neighbours[v]!;
        if (list.length === 0) bary.set(v, pos[v]!);
        else {
          let sum = 0;
          for (const w of list) sum += pos[w]!;
          bary.set(v, sum / list.length);
        }
      }
      layer.sort((a, b) => bary.get(a)! - bary.get(b)! || pos[a]! - pos[b]!);
      layer.forEach((v, i) => (pos[v] = layer.length > 1 ? i / (layer.length - 1) : 0.5));
    }
  };
  for (let i = 0; i < 4; i++) sweep(i % 2 === 0 ? inc : out);

  // 4. Cross-axis coordinates: aim at neighbours' mean, keep order, no overlaps.
  const crossSize = direction === "LR" ? NODE_HEIGHT : NODE_WIDTH;
  const mainSize = direction === "LR" ? NODE_WIDTH : NODE_HEIGHT;
  const cell = crossSize + spacing.nodesep;
  const tallest = Math.max(...layers.map((l) => l.length));
  const cross = new Float64Array(n);
  for (const layer of layers) {
    const offset = ((tallest - layer.length) * cell) / 2;
    layer.forEach((v, i) => (cross[v] = offset + i * cell + crossSize / 2));
  }
  for (let iter = 0; iter < 3; iter++) {
    for (const layer of layers) {
      const desired = layer.map((v) => {
        const list = [...inc[v]!, ...out[v]!];
        if (list.length === 0) return cross[v]!;
        let sum = 0;
        for (const w of list) sum += cross[w]!;
        return (cross[v]! + sum / list.length) / 2;
      });
      // forward pass keeps the minimum gap, backward pass re-centres the block.
      for (let i = 1; i < desired.length; i++) desired[i] = Math.max(desired[i]!, desired[i - 1]! + cell);
      for (let i = desired.length - 2; i >= 0; i--) {
        desired[i] = Math.min(desired[i]!, desired[i + 1]! - cell);
      }
      layer.forEach((v, i) => (cross[v] = desired[i]!));
    }
  }
  let minCross = Infinity;
  for (let v = 0; v < n; v++) minCross = Math.min(minCross, cross[v]!);
  const shift = crossSize / 2 - minCross;

  const centres = new Map<string, XYPosition>();
  for (let v = 0; v < n; v++) {
    const main = rank[v]! * (mainSize + spacing.ranksep) + mainSize / 2;
    const c = cross[v]! + shift;
    centres.set(paths[v]!, direction === "LR" ? { x: main, y: c } : { x: c, y: main });
  }
  return centres;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

// ---------------------------------------------------------------------------
// Folder grouping / colours
// ---------------------------------------------------------------------------

/** Generic container directories whose child is the meaningful "module" folder. */
const CONTAINER_DIRS = new Set(["src", "lib", "libs", "packages", "apps", "app", "pkg"]);

export const ROOT_FOLDER = "(root)";

/**
 * The folder a file is grouped under: its top-level directory, or `container/child` for generic
 * containers like `src/` or `packages/` (so `src/api/x.ts` → `src/api`). Root files → `(root)`.
 */
export function topLevelFolder(path: string): string {
  const segments = path.split("/").filter(Boolean);
  if (segments.length <= 1) return ROOT_FOLDER;
  const first = segments[0] ?? ROOT_FOLDER;
  if (CONTAINER_DIRS.has(first) && segments.length > 2) {
    return `${first}/${segments[1] ?? ""}`;
  }
  return first;
}

/** 32-bit FNV-1a — tiny, fast, deterministic across runs/platforms. */
export function hashString(value: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < value.length; i++) {
    hash ^= value.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** Stable hue (0–359) for a folder name. */
export function folderHue(folder: string): number {
  return hashString(folder) % 360;
}

/** CSS colour for a folder (reads well on both themes). */
export function folderColor(folder: string): string {
  if (folder === ROOT_FOLDER) return "oklch(0.7 0.02 286)";
  return `oklch(0.72 0.15 ${folderHue(folder)})`;
}

export type FolderGroup = {
  folder: string;
  hue: number;
  color: string;
  paths: string[];
};

/** Group paths by `topLevelFolder`, sorted by folder name; paths inside a group are sorted too. */
export function groupByFolder(paths: Iterable<string>): FolderGroup[] {
  const groups = new Map<string, string[]>();
  for (const path of paths) {
    const folder = topLevelFolder(path);
    const list = groups.get(folder);
    if (list) list.push(path);
    else groups.set(folder, [path]);
  }
  return Array.from(groups.entries())
    .sort(([a], [b]) => compareStrings(a, b))
    .map(([folder, list]) => ({
      folder,
      hue: folderHue(folder),
      color: folderColor(folder),
      paths: list.sort(compareStrings),
    }));
}

// ---------------------------------------------------------------------------
// Filtering
// ---------------------------------------------------------------------------

export type GraphFilters = {
  /** Case-insensitive; every whitespace-separated term must appear in the path. */
  query: string;
  /** Empty set = all roles. */
  roles: ReadonlySet<FileRole>;
  /** Empty set = all languages. */
  languages: ReadonlySet<Language>;
  cyclesOnly: boolean;
  hideIsolated: boolean;
  hideTests: boolean;
};

export const DEFAULT_FILTERS: GraphFilters = {
  query: "",
  roles: new Set(),
  languages: new Set(),
  cyclesOnly: false,
  hideIsolated: false,
  hideTests: false,
};

const TEST_DIR_RE = /(^|\/)(tests?|__tests__|__mocks__|spec|specs|e2e|testing)\//i;
const TEST_FILE_RE =
  /(^|\/)(test_[^/]*\.py|[^/]*_test\.py|conftest\.py|[^/]*\.(test|spec)\.[cm]?[jt]sx?|[^/]*_(unit)?tests?\.(c|cc|cpp|cxx)|tests?_[^/]*\.(c|cc|cpp|cxx))$/i;

/** Heuristic: is this a test / fixture file? */
export function isTestPath(path: string): boolean {
  return TEST_DIR_RE.test(path) || TEST_FILE_RE.test(path);
}

export function hasActiveFilters(filters: GraphFilters): boolean {
  return (
    filters.query.trim() !== "" ||
    filters.roles.size > 0 ||
    filters.languages.size > 0 ||
    filters.cyclesOnly ||
    filters.hideIsolated ||
    filters.hideTests
  );
}

/** Paths of nodes passing every active filter (in graph order). */
export function filterGraph(graph: Pick<Graph, "nodes">, filters: GraphFilters): Set<string> {
  const terms = filters.query.toLowerCase().split(/\s+/).filter(Boolean);
  const visible = new Set<string>();
  for (const node of graph.nodes) {
    if (filters.roles.size > 0 && !filters.roles.has(node.role)) continue;
    if (filters.languages.size > 0 && !filters.languages.has(node.language)) continue;
    if (filters.cyclesOnly && !node.is_circular) continue;
    if (filters.hideIsolated && node.role === "ISOLATED") continue;
    if (filters.hideTests && isTestPath(node.path)) continue;
    if (terms.length > 0) {
      const lower = node.path.toLowerCase();
      if (!terms.every((t) => lower.includes(t))) continue;
    }
    visible.add(node.path);
  }
  return visible;
}

// ---------------------------------------------------------------------------
// Path helpers
// ---------------------------------------------------------------------------

export function fileName(path: string): string {
  const idx = path.lastIndexOf("/");
  return idx === -1 ? path : path.slice(idx + 1);
}

export function dirName(path: string): string {
  const idx = path.lastIndexOf("/");
  return idx === -1 ? "" : path.slice(0, idx);
}
