import type {
  DvChecklistItem,
  DvStatus,
  EdgeRelation,
  GraphEdge,
  GraphIndex,
  GraphNode,
  NodeKind,
  OnboardingQaItem,
  StatusHalo,
} from "../types";

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isUnknownArray(value: unknown): value is readonly unknown[] {
  return Array.isArray(value);
}

function isNodeKind(value: unknown): value is NodeKind {
  return value === "milestone" || value === "subsystem" || value === "adr" || value === "block";
}

function isStatusHalo(value: unknown): value is StatusHalo {
  return value === "amber" || value === "blue" || value === "red" || value === "green";
}

function isEdgeRelation(value: unknown): value is EdgeRelation {
  return (
    value === "implements" ||
    value === "belongs_to" ||
    value === "depends_on" ||
    value === "supersedes"
  );
}

function expectString(obj: Record<string, unknown>, field: string, context: string): string {
  const value = obj[field];
  if (typeof value !== "string") {
    throw new Error(`${context}.${field} must be a string`);
  }
  return value;
}

function expectNullableString(
  obj: Record<string, unknown>,
  field: string,
  context: string,
): string | null {
  const value = obj[field];
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value !== "string") {
    throw new Error(`${context}.${field} must be a string or null`);
  }
  return value;
}

function expectBoolean(obj: Record<string, unknown>, field: string, context: string): boolean {
  const value = obj[field];
  if (typeof value !== "boolean") {
    throw new Error(`${context}.${field} must be a boolean`);
  }
  return value;
}

function expectNonNegativeNumber(
  obj: Record<string, unknown>,
  field: string,
  context: string,
): number {
  const value = obj[field];
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    throw new Error(`${context}.${field} must be a non-negative finite number`);
  }
  return value;
}

function expectStringArray(
  obj: Record<string, unknown>,
  field: string,
  context: string,
): string[] {
  const raw = obj[field];
  if (!isUnknownArray(raw)) {
    throw new Error(`${context}.${field} must be an array`);
  }
  const result: string[] = [];
  for (let i = 0; i < raw.length; i += 1) {
    const item = raw[i];
    if (typeof item !== "string") {
      throw new Error(`${context}.${field}[${i}] must be a string`);
    }
    result.push(item);
  }
  return result;
}

function parseChecklistItem(raw: unknown, context: string): DvChecklistItem {
  if (!isPlainObject(raw)) {
    throw new Error(`${context} must be an object`);
  }
  return {
    text: expectString(raw, "text", context),
    done: expectBoolean(raw, "done", context),
  };
}

function parseDvStatus(raw: unknown, context: string): DvStatus | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  if (!isPlainObject(raw)) {
    throw new Error(`${context} must be an object or null`);
  }
  const rawChecklist = raw["checklist"];
  if (!isUnknownArray(rawChecklist)) {
    throw new Error(`${context}.checklist must be an array`);
  }
  const checklist: DvChecklistItem[] = [];
  for (let i = 0; i < rawChecklist.length; i += 1) {
    checklist.push(parseChecklistItem(rawChecklist[i], `${context}.checklist[${i}]`));
  }
  return {
    dv_id: expectString(raw, "dv_id", context),
    issue_state: expectString(raw, "issue_state", context),
    rtl_author: expectString(raw, "rtl_author", context),
    verified_by: expectNullableString(raw, "verified_by", context),
    checklist,
  };
}

function parseOnboardingQaItem(raw: unknown, context: string): OnboardingQaItem {
  if (!isPlainObject(raw)) {
    throw new Error(`${context} must be an object`);
  }
  return {
    id: expectString(raw, "id", context),
    question: expectString(raw, "question", context),
    expected_concepts: expectStringArray(raw, "expected_concepts", context),
    follow_up_prompt: expectString(raw, "follow_up_prompt", context),
    reference_answer: expectString(raw, "reference_answer", context),
    source_adr: expectString(raw, "source_adr", context),
  };
}

function parseGraphNode(raw: unknown, index: number): GraphNode {
  const context = `nodes[${index}]`;
  if (!isPlainObject(raw)) {
    throw new Error(`${context} must be an object`);
  }
  const kindRaw = raw["kind"];
  if (!isNodeKind(kindRaw)) {
    throw new Error(`${context}.kind must be milestone, subsystem, adr, or block`);
  }
  const haloRaw = raw["status_halo"];
  if (!isStatusHalo(haloRaw)) {
    throw new Error(`${context}.status_halo must be amber, blue, red, or green`);
  }
  const rawQa = raw["onboarding_qa"];
  if (!isUnknownArray(rawQa)) {
    throw new Error(`${context}.onboarding_qa must be an array`);
  }
  const onboarding_qa: OnboardingQaItem[] = [];
  for (let i = 0; i < rawQa.length; i += 1) {
    onboarding_qa.push(parseOnboardingQaItem(rawQa[i], `${context}.onboarding_qa[${i}]`));
  }

  return {
    id: expectString(raw, "id", context),
    kind: kindRaw,
    label: expectString(raw, "label", context),
    subsystem: expectNullableString(raw, "subsystem", context),
    status_halo: haloRaw,
    superseded: expectBoolean(raw, "superseded", context),
    superseded_by: expectNullableString(raw, "superseded_by", context),
    downstream_count: expectNonNegativeNumber(raw, "downstream_count", context),
    summary: expectString(raw, "summary", context),
    quantitative_rationale: expectString(raw, "quantitative_rationale", context),
    files: expectStringArray(raw, "files", context),
    dv_status: parseDvStatus(raw["dv_status"], `${context}.dv_status`),
    onboarding_qa,
  };
}

function parseGraphEdge(raw: unknown, index: number): GraphEdge {
  const context = `edges[${index}]`;
  if (!isPlainObject(raw)) {
    throw new Error(`${context} must be an object`);
  }
  const relationRaw = raw["relation"];
  if (!isEdgeRelation(relationRaw)) {
    throw new Error(
      `${context}.relation must be implements, belongs_to, depends_on, or supersedes`,
    );
  }
  return {
    source: expectString(raw, "source", context),
    target: expectString(raw, "target", context),
    relation: relationRaw,
  };
}

export function parseGraphIndex(raw: unknown): GraphIndex {
  if (!isPlainObject(raw)) {
    throw new Error("graph-index.json root must be a JSON object");
  }
  const rawNodes = raw["nodes"];
  if (!isUnknownArray(rawNodes)) {
    throw new Error("graph-index.json nodes must be an array");
  }
  const rawEdges = raw["edges"];
  if (!isUnknownArray(rawEdges)) {
    throw new Error("graph-index.json edges must be an array");
  }

  const nodes: GraphNode[] = [];
  const seenIds = new Set<string>();
  for (let i = 0; i < rawNodes.length; i += 1) {
    const parsedNode = parseGraphNode(rawNodes[i], i);
    if (seenIds.has(parsedNode.id)) {
      throw new Error(`Duplicate node id in graph-index.json: ${parsedNode.id}`);
    }
    seenIds.add(parsedNode.id);
    nodes.push(parsedNode);
  }

  const edges: GraphEdge[] = [];
  for (let i = 0; i < rawEdges.length; i += 1) {
    edges.push(parseGraphEdge(rawEdges[i], i));
  }

  return {
    schema_version: expectString(raw, "schema_version", "root"),
    generated_at: expectString(raw, "generated_at", "root"),
    project_name: expectString(raw, "project_name", "root"),
    target_milestone: expectString(raw, "target_milestone", "root"),
    llm_model: expectString(raw, "llm_model", "root"),
    subsystems: expectStringArray(raw, "subsystems", "root"),
    nodes,
    edges,
  };
}
