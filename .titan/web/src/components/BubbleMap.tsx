import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import ForceGraph2D from "react-force-graph-2d";
import type { GraphEdge, GraphNode } from "../types";
import {
  STATUS_HALO_HEX,
  STATUS_HALO_LABEL,
  computeHaloRadius,
  computeHopDistances,
  computeNodeRadius,
  getSubsystemFillColor,
  isNodeDimmed,
} from "../lib/graphSelectors";

export interface BubbleMapProps {
  readonly visibleNodes: readonly GraphNode[];
  readonly visibleLinks: readonly GraphEdge[];
  readonly subsystems: readonly string[];
  readonly selectedNodeId: string | null;
  readonly onSelectNode: (nodeId: string | null) => void;
}

const DEFAULT_CANVAS_WIDTH = 800;
const DEFAULT_CANVAS_HEIGHT = 560;

function resolveEndpointId(endpoint: unknown): string {
  if (typeof endpoint === "string") {
    return endpoint;
  }
  if (typeof endpoint === "number") {
    return String(endpoint);
  }
  if (typeof endpoint === "object" && endpoint !== null && "id" in endpoint) {
    const rawId = endpoint.id;
    if (typeof rawId === "string") {
      return rawId;
    }
    if (typeof rawId === "number") {
      return String(rawId);
    }
  }
  return "";
}

export function BubbleMap({
  visibleNodes,
  visibleLinks,
  subsystems,
  selectedNodeId,
  onSelectNode,
}: BubbleMapProps) {
  const canvasWrapperRef = useRef<HTMLDivElement | null>(null);
  const [canvasSize, setCanvasSize] = useState<{ readonly width: number; readonly height: number }>({
    width: DEFAULT_CANVAS_WIDTH,
    height: DEFAULT_CANVAS_HEIGHT,
  });

  useEffect(() => {
    const element = canvasWrapperRef.current;
    if (!element) {
      return;
    }

    const updateFromRect = (width: number, height: number): void => {
      if (width > 0 && height > 0) {
        const nextWidth = Math.max(280, Math.floor(width));
        const nextHeight = Math.max(360, Math.floor(height));
        setCanvasSize((prev) =>
          prev.width === nextWidth && prev.height === nextHeight
            ? prev
            : { width: nextWidth, height: nextHeight },
        );
      }
    };

    const initialRect = element.getBoundingClientRect();
    updateFromRect(initialRect.width, initialRect.height);

    if (typeof ResizeObserver === "undefined") {
      return;
    }

    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) {
        return;
      }
      updateFromRect(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(element);
    return () => {
      observer.disconnect();
    };
  }, []);

  const nodeById = useMemo(() => {
    const map = new Map<string, GraphNode>();
    for (const node of visibleNodes) {
      map.set(node.id, node);
    }
    return map;
  }, [visibleNodes]);

  const hopDistances = useMemo(
    () =>
      computeHopDistances({
        selectedNodeId,
        visibleNodes,
        visibleLinks,
      }),
    [selectedNodeId, visibleNodes, visibleLinks],
  );

  const dimmedCount = useMemo(() => {
    if (selectedNodeId === null) {
      return 0;
    }
    let count = 0;
    for (const node of visibleNodes) {
      if (isNodeDimmed({ nodeId: node.id, selectedNodeId, hopDistances })) {
        count += 1;
      }
    }
    return count;
  }, [visibleNodes, selectedNodeId, hopDistances]);

  const graphData = useMemo(
    () => ({
      nodes: visibleNodes.map((node) => ({ ...node })),
      links: visibleLinks.map((edge) => ({ ...edge })),
    }),
    [visibleNodes, visibleLinks],
  );

  const handleToggleNode = useCallback(
    (nodeId: string) => {
      if (!nodeById.has(nodeId)) {
        return;
      }
      onSelectNode(selectedNodeId === nodeId ? null : nodeId);
    },
    [nodeById, selectedNodeId, onSelectNode],
  );

  return (
    <div
      data-testid="bubble-map-container"
      data-selected-node={selectedNodeId ?? ""}
      data-visible-count={String(visibleNodes.length)}
      data-dimmed-count={String(dimmedCount)}
      className="grid grid-cols-1 gap-4 lg:grid-cols-12"
    >
      <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-950 lg:col-span-8">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900/70 px-4 py-2.5 text-xs text-slate-300">
          <div className="flex flex-wrap items-center gap-3">
            <span className="font-semibold text-slate-200">Status Halos:</span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-amber-500" />
              Amber (Open PR / Prototype)
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-blue-500" />
              Blue (Needs DV)
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-red-500" />
              Red (DV Bug)
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-full bg-emerald-500" />
              Green (DV Verified)
            </span>
          </div>
          <div className="flex items-center gap-2">
            {selectedNodeId !== null && (
              <span className="text-sky-300">
                2-hop focus active ({dimmedCount} dimmed)
              </span>
            )}
            <button
              type="button"
              data-testid="clear-selection"
              onClick={() => onSelectNode(null)}
              className={`rounded-md border px-2.5 py-1 text-xs font-medium transition ${
                selectedNodeId !== null
                  ? "border-sky-500/50 bg-sky-500/15 text-sky-200 hover:bg-sky-500/25"
                  : "border-slate-700 bg-slate-800/60 text-slate-400 hover:border-slate-600 hover:text-slate-200"
              }`}
            >
              Clear Focus
            </button>
          </div>
        </div>

        <div
          ref={canvasWrapperRef}
          className="relative min-h-[560px] w-full flex-1 bg-slate-950"
        >
          {visibleNodes.length === 0 ? (
            <div className="flex h-[560px] items-center justify-center p-6 text-sm text-slate-400">
              No graph nodes match the active filter combination.
            </div>
          ) : (
            <ForceGraph2D
              width={canvasSize.width}
              height={canvasSize.height}
              graphData={graphData}
              backgroundColor="#020617"
              cooldownTicks={80}
              onBackgroundClick={() => onSelectNode(null)}
              onNodeClick={(node) => {
                const clickedId = resolveEndpointId(node);
                if (clickedId.length > 0) {
                  handleToggleNode(clickedId);
                }
              }}
              linkWidth={(link) => {
                if (selectedNodeId === null) {
                  return 1.5;
                }
                const srcId = resolveEndpointId(link.source);
                const dstId = resolveEndpointId(link.target);
                const srcDim = isNodeDimmed({ nodeId: srcId, selectedNodeId, hopDistances });
                const dstDim = isNodeDimmed({ nodeId: dstId, selectedNodeId, hopDistances });
                return !srcDim && !dstDim ? 2.2 : 0.9;
              }}
              linkColor={(link) => {
                if (selectedNodeId === null) {
                  return "rgba(148, 163, 184, 0.35)";
                }
                const srcId = resolveEndpointId(link.source);
                const dstId = resolveEndpointId(link.target);
                const srcDim = isNodeDimmed({ nodeId: srcId, selectedNodeId, hopDistances });
                const dstDim = isNodeDimmed({ nodeId: dstId, selectedNodeId, hopDistances });
                return !srcDim && !dstDim
                  ? "rgba(125, 211, 252, 0.72)"
                  : "rgba(148, 163, 184, 0.06)";
              }}
              nodePointerAreaPaint={(node, paintColor, ctx) => {
                const nodeId = resolveEndpointId(node);
                const domainNode = nodeById.get(nodeId);
                if (!domainNode) {
                  return;
                }
                const x = typeof node.x === "number" && Number.isFinite(node.x) ? node.x : 0;
                const y = typeof node.y === "number" && Number.isFinite(node.y) ? node.y : 0;
                const hitRadius = computeHaloRadius(domainNode) + 2;
                ctx.fillStyle = paintColor;
                ctx.beginPath();
                ctx.arc(x, y, hitRadius, 0, 2 * Math.PI, false);
                ctx.fill();
              }}
              nodeCanvasObject={(node, ctx, globalScale) => {
                const nodeId = resolveEndpointId(node);
                const domainNode = nodeById.get(nodeId);
                if (!domainNode) {
                  return;
                }
                const x = typeof node.x === "number" && Number.isFinite(node.x) ? node.x : 0;
                const y = typeof node.y === "number" && Number.isFinite(node.y) ? node.y : 0;

                const dimmed = isNodeDimmed({
                  nodeId: domainNode.id,
                  selectedNodeId,
                  hopDistances,
                });
                const isSelected = selectedNodeId === domainNode.id;
                const innerRadius = computeNodeRadius(domainNode);
                const haloRadius = computeHaloRadius(domainNode);
                const fillColor = getSubsystemFillColor({
                  subsystem: domainNode.subsystem,
                  kind: domainNode.kind,
                  subsystems,
                });
                const haloColor = STATUS_HALO_HEX[domainNode.status_halo];

                ctx.save();
                ctx.globalAlpha = dimmed ? 0.12 : 1.0;

                ctx.beginPath();
                ctx.arc(x, y, haloRadius, 0, 2 * Math.PI, false);
                ctx.strokeStyle = haloColor;
                ctx.lineWidth = isSelected ? 3.5 : 2.5;
                ctx.stroke();

                if (isSelected) {
                  ctx.beginPath();
                  ctx.arc(x, y, haloRadius + 3.5, 0, 2 * Math.PI, false);
                  ctx.strokeStyle = "#f8fafc";
                  ctx.lineWidth = 1.5;
                  ctx.stroke();
                }

                ctx.beginPath();
                ctx.arc(x, y, innerRadius, 0, 2 * Math.PI, false);
                ctx.fillStyle = fillColor;
                ctx.fill();

                const fontSize = Math.max(9, Math.min(13, 11 / Math.max(0.65, globalScale)));
                ctx.font = `600 ${fontSize}px ui-sans-serif, system-ui, sans-serif`;
                ctx.textAlign = "center";
                ctx.textBaseline = "top";
                ctx.fillStyle = "#e2e8f0";
                const shortLabel =
                  domainNode.label.length > 30
                    ? `${domainNode.label.slice(0, 28)}...`
                    : domainNode.label;
                ctx.fillText(shortLabel, x, y + haloRadius + 3);

                ctx.restore();
              }}
            />
          )}
        </div>
      </div>

      <div className="flex max-h-[620px] flex-col rounded-xl border border-slate-800 bg-slate-900/90 lg:col-span-4">
        <div className="border-b border-slate-800 px-4 py-3">
          <h2 className="text-sm font-semibold text-slate-100">Node Index</h2>
          <p className="mt-0.5 text-xs text-slate-400">
            Select any bubble or index entry to inspect details and isolate its 2-hop neighborhood.
          </p>
        </div>

        <div className="flex-1 space-y-1.5 overflow-y-auto p-3">
          {visibleNodes.map((node) => {
            const dimmed = isNodeDimmed({
              nodeId: node.id,
              selectedNodeId,
              hopDistances,
            });
            const isSelected = selectedNodeId === node.id;
            const haloColor = STATUS_HALO_HEX[node.status_halo];
            const hopCount = hopDistances.get(node.id);

            return (
              <button
                key={node.id}
                type="button"
                data-testid={`node-item-${node.id}`}
                data-dimmed={dimmed ? "true" : "false"}
                data-halo={node.status_halo}
                onClick={() => handleToggleNode(node.id)}
                className={`flex w-full items-start justify-between gap-2 rounded-lg border px-3 py-2 text-left transition ${
                  isSelected
                    ? "border-sky-400 bg-sky-500/15 text-white"
                    : "border-slate-800 bg-slate-950/70 text-slate-200 hover:border-slate-700"
                } ${dimmed ? "opacity-35" : "opacity-100"}`}
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <span
                      className="h-2.5 w-2.5 shrink-0 rounded-full"
                      style={{ backgroundColor: haloColor }}
                      title={STATUS_HALO_LABEL[node.status_halo]}
                    />
                    <span className="truncate text-xs font-semibold">{node.label}</span>
                  </div>
                  <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-slate-400">
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 uppercase tracking-wide text-slate-300">
                      {node.kind}
                    </span>
                    {node.subsystem !== null && <span>{node.subsystem}</span>}
                    {node.superseded && (
                      <span className="rounded bg-amber-500/20 px-1.5 py-0.5 text-amber-300">
                        superseded
                      </span>
                    )}
                  </div>
                </div>

                <div className="shrink-0 text-right text-[11px] text-slate-400">
                  <div>dep:{node.downstream_count}</div>
                  {selectedNodeId !== null && (
                    <div className={dimmed ? "text-slate-500" : "text-sky-300"}>
                      {hopCount !== undefined ? `${hopCount}h` : ">2h"}
                    </div>
                  )}
                </div>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
