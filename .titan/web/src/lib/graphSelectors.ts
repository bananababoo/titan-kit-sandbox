import type {
  FilterState,
  GraphEdge,
  GraphIndex,
  GraphNode,
  NodeKind,
  StatusHalo,
} from "../types";

export const STATUS_HALO_HEX: Readonly<Record<StatusHalo, string>> = {
  amber: "#f59e0b",
  blue: "#3b82f6",
  red: "#ef4444",
  green: "#10b981",
};

export const STATUS_HALO_LABEL: Readonly<Record<StatusHalo, string>> = {
  amber: "In Flight / Prototype",
  blue: "Needs DV",
  red: "DV Bug Open",
  green: "DV Verified",
};

const SUBSYSTEM_PALETTE: readonly string[] = [
  "#0ea5e9",
  "#8b5cf6",
  "#ec4899",
  "#14b8a6",
  "#f97316",
  "#84cc16",
  "#06b6d4",
  "#a855f7",
];

const MILESTONE_FILL = "#6366f1";
const BASE_NODE_RADIUS = 7.5;
const DOWNSTREAM_RADIUS_SCALE = 3.2;
const HALO_RING_OFFSET = 4.5;

export function computeNodeRadius(node: GraphNode): number {
  return BASE_NODE_RADIUS + DOWNSTREAM_RADIUS_SCALE * Math.sqrt(Math.max(0, node.downstream_count));
}

export function computeHaloRadius(node: GraphNode): number {
  return computeNodeRadius(node) + HALO_RING_OFFSET;
}

function hashString(input: string): number {
  let hash = 0;
  for (let i = 0; i < input.length; i += 1) {
    hash = (hash * 31 + input.charCodeAt(i)) >>> 0;
  }
  return hash;
}

export function getSubsystemFillColor(args: {
  readonly subsystem: string | null;
  readonly kind: NodeKind;
  readonly subsystems: readonly string[];
}): string {
  const { subsystem, kind, subsystems } = args;
  if (kind === "milestone" || subsystem === null) {
    return MILESTONE_FILL;
  }
  const index = subsystems.indexOf(subsystem);
  const paletteIndex =
    index >= 0 ? index % SUBSYSTEM_PALETTE.length : hashString(subsystem) % SUBSYSTEM_PALETTE.length;
  return SUBSYSTEM_PALETTE[paletteIndex] ?? MILESTONE_FILL;
}

export interface VisibleGraphSlice {
  readonly visibleNodes: GraphNode[];
  readonly visibleNodeIds: ReadonlySet<string>;
  readonly visibleLinks: GraphEdge[];
}

export function selectVisibleGraph(args: {
  readonly graph: GraphIndex;
  readonly filters: FilterState;
}): VisibleGraphSlice {
  const { graph, filters } = args;
  const visibleNodes = graph.nodes.filter((node) => {
    if (filters.halo !== "all" && node.status_halo !== filters.halo) {
      return false;
    }
    if (filters.subsystem !== "ALL" && node.subsystem !== filters.subsystem) {
      return false;
    }
    if (filters.hideSuperseded && node.superseded) {
      return false;
    }
    return true;
  });

  const visibleNodeIds = new Set<string>(visibleNodes.map((node) => node.id));
  const visibleLinks = graph.edges.filter(
    (edge) => visibleNodeIds.has(edge.source) && visibleNodeIds.has(edge.target),
  );

  return {
    visibleNodes,
    visibleNodeIds,
    visibleLinks,
  };
}

export function computeHopDistances(args: {
  readonly selectedNodeId: string | null;
  readonly visibleNodes: readonly GraphNode[];
  readonly visibleLinks: readonly GraphEdge[];
}): ReadonlyMap<string, number> {
  const { selectedNodeId, visibleNodes, visibleLinks } = args;
  const distances = new Map<string, number>();
  if (selectedNodeId === null) {
    return distances;
  }

  const adjacency = new Map<string, string[]>();
  for (const node of visibleNodes) {
    adjacency.set(node.id, []);
  }
  if (!adjacency.has(selectedNodeId)) {
    return distances;
  }

  for (const edge of visibleLinks) {
    const srcNeighbors = adjacency.get(edge.source);
    const dstNeighbors = adjacency.get(edge.target);
    if (srcNeighbors && dstNeighbors) {
      srcNeighbors.push(edge.target);
      dstNeighbors.push(edge.source);
    }
  }

  distances.set(selectedNodeId, 0);
  const queue: string[] = [selectedNodeId];
  let head = 0;

  while (head < queue.length) {
    const current = queue[head];
    head += 1;
    if (current === undefined) {
      continue;
    }
    const currentDistance = distances.get(current) ?? 0;
    const neighbors = adjacency.get(current);
    if (!neighbors) {
      continue;
    }
    for (const neighbor of neighbors) {
      if (!distances.has(neighbor)) {
        distances.set(neighbor, currentDistance + 1);
        queue.push(neighbor);
      }
    }
  }

  return distances;
}

export function isNodeDimmed(args: {
  readonly nodeId: string;
  readonly selectedNodeId: string | null;
  readonly hopDistances: ReadonlyMap<string, number>;
}): boolean {
  const { nodeId, selectedNodeId, hopDistances } = args;
  if (selectedNodeId === null) {
    return false;
  }
  const distance = hopDistances.get(nodeId);
  return distance === undefined || distance > 2;
}

export function formatNodeMarkdown(node: GraphNode): string {
  const lines: string[] = [
    `# ${node.label}`,
    "",
    `- **ID:** \`${node.id}\``,
    `- **Kind:** ${node.kind}`,
    `- **Subsystem:** ${node.subsystem ?? "Root Milestone"}`,
    `- **Status:** ${STATUS_HALO_LABEL[node.status_halo]} (${node.status_halo})`,
    `- **Downstream Dependents:** ${node.downstream_count}`,
  ];

  if (node.superseded) {
    lines.push(`- **Superseded By:** ${node.superseded_by ?? "newer ADR"}`);
  }

  lines.push("", "## Summary", node.summary, "", "## Quantitative Rationale", node.quantitative_rationale);

  if (node.files.length > 0) {
    lines.push("", "## Linked Files");
    for (const filePath of node.files) {
      lines.push(`- \`${filePath}\``);
    }
  }

  if (node.dv_status !== null) {
    lines.push(
      "",
      `## Verification (${node.dv_status.dv_id})`,
      `- **State:** ${node.dv_status.issue_state}`,
      `- **RTL Author:** ${node.dv_status.rtl_author}`,
      `- **Verified By:** ${node.dv_status.verified_by ?? "Pending second-key signoff"}`,
      "",
      "### Break-This Checklist",
    );
    for (const item of node.dv_status.checklist) {
      lines.push(`- [${item.done ? "x" : " "}] ${item.text}`);
    }
  }

  return lines.join("\n");
}

function escapeCsvCell(value: string): string {
  if (/[",\n\r]/.test(value)) {
    return `"${value.replace(/"/g, '""')}"`;
  }
  return value;
}

export function formatNodeCsv(node: GraphNode): string {
  const headers = [
    "id",
    "kind",
    "label",
    "subsystem",
    "status_halo",
    "superseded",
    "downstream_count",
    "dv_id",
    "dv_state",
    "rtl_author",
    "verified_by",
    "files",
    "summary",
    "quantitative_rationale",
  ];
  const row = [
    node.id,
    node.kind,
    node.label,
    node.subsystem ?? "",
    node.status_halo,
    String(node.superseded),
    String(node.downstream_count),
    node.dv_status?.dv_id ?? "",
    node.dv_status?.issue_state ?? "",
    node.dv_status?.rtl_author ?? "",
    node.dv_status?.verified_by ?? "",
    node.files.join(";"),
    node.summary,
    node.quantitative_rationale,
  ];
  return `${headers.join(",")}\n${row.map(escapeCsvCell).join(",")}`;
}
