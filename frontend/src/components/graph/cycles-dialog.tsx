"use client";

import { RefreshCcw } from "lucide-react";
import * as React from "react";

import { CYCLE_COLOR } from "@/components/graph/graph-style";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { fileName } from "@/lib/graph/layout";
import { MAX_REPORTED_CYCLES, cn, formatNumber } from "@/lib/utils";

export type CyclesDialogProps = {
  cycles: string[][];
  /** Number of files that sit on any cycle (complete, unlike `cycles`). */
  circularFileCount: number;
  /** Files per cycle group (strongly connected component), largest first. */
  cycleGroupSizes?: number[];
  onNavigate: (path: string) => void;
  isolated: boolean;
  onIsolateChange: (isolated: boolean) => void;
  className?: string;
};

/** Toolbar button + dialog listing every reported import cycle as a clickable chain. */
export function CyclesDialog({
  cycles,
  circularFileCount,
  cycleGroupSizes = [],
  onNavigate,
  isolated,
  onIsolateChange,
  className,
}: CyclesDialogProps) {
  const [open, setOpen] = React.useState(false);
  const truncated = cycles.length >= MAX_REPORTED_CYCLES;
  // Shortest loops first: they have the fewest edges to choose from when breaking them.
  const ordered = React.useMemo(
    () => [...cycles].sort((a, b) => a.length - b.length || a.join("\n").localeCompare(b.join("\n"))),
    [cycles],
  );
  const groups = cycleGroupSizes.length || (cycles.length > 0 ? 1 : 0);
  const largest = cycleGroupSizes[0] ?? 0;

  const go = (path: string) => {
    setOpen(false);
    onNavigate(path);
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          variant="outline"
          size="sm"
          className={cn("gap-1.5", className)}
          aria-label={`List ${cycles.length}${truncated ? "+" : ""} circular dependencies`}
          disabled={cycles.length === 0}
        >
          <RefreshCcw aria-hidden />
          <span className="hidden xl:inline">List cycles</span>
          <span className="tabular-nums">
            {cycles.length}
            {truncated ? "+" : ""}
          </span>
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[85vh] grid-rows-[auto_minmax(0,1fr)_auto] sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Circular dependencies</DialogTitle>
          <DialogDescription>
            {formatNumber(circularFileCount)} file{circularFileCount === 1 ? "" : "s"} sit in{" "}
            {groups} cycle group{groups === 1 ? "" : "s"}
            {largest > 1 ? ` (largest: ${formatNumber(largest)} files)` : ""}.{" "}
            {truncated
              ? `A group that big contains far more loops than anyone could read, so these are the ${MAX_REPORTED_CYCLES} shortest loops through the best-connected files of each group: the cheapest edges to cut.`
              : `${cycles.length} loop${cycles.length === 1 ? "" : "s"}, shortest first.`}{" "}
            Each arrow means &ldquo;imports&rdquo;. Break one edge to untangle a loop.
          </DialogDescription>
        </DialogHeader>
        <ol className="min-h-0 space-y-2 overflow-y-auto pr-1">
          {ordered.map((cycle, i) => {
            const first = cycle[0];
            return (
              <li key={cycle.join("|")} className="rounded-md border bg-muted/20 px-3 py-2">
                <div className="mb-1 flex items-center gap-2 text-[11px] text-muted-foreground">
                  <span className="font-mono">#{i + 1}</span>
                  <span>
                    {cycle.length} file{cycle.length === 1 ? "" : "s"}
                  </span>
                </div>
                <p className="flex flex-wrap items-center gap-x-1 gap-y-1 font-mono text-xs">
                  {cycle.map((path, j) => (
                    <React.Fragment key={`${path}-${j}`}>
                      <button
                        type="button"
                        onClick={() => go(path)}
                        title={path}
                        className="rounded px-1 py-0.5 hover:bg-accent focus-visible:outline-2 focus-visible:outline-ring"
                      >
                        {fileName(path)}
                      </button>
                      <span aria-hidden style={{ color: CYCLE_COLOR }}>
                        →
                      </span>
                    </React.Fragment>
                  ))}
                  {first !== undefined && (
                    <span className="px-1 text-muted-foreground" title={first}>
                      {fileName(first)}
                    </span>
                  )}
                  <span className="sr-only">(back to the start)</span>
                </p>
              </li>
            );
          })}
        </ol>
        <div className="flex justify-end">
          <Button
            variant={isolated ? "secondary" : "default"}
            size="sm"
            aria-pressed={isolated}
            onClick={() => {
              onIsolateChange(!isolated);
              setOpen(false);
            }}
          >
            {isolated ? "Show the whole graph" : "Isolate cycles on graph"}
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
