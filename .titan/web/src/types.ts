export type NodeKind = "milestone" | "subsystem" | "adr" | "block";

export type StatusHalo = "amber" | "blue" | "red" | "green";

export type EdgeRelation = "implements" | "belongs_to" | "depends_on" | "supersedes";

export interface DvChecklistItem {
  readonly text: string;
  readonly done: boolean;
}

export interface DvStatus {
  readonly dv_id: string;
  readonly issue_state: string;
  readonly rtl_author: string;
  readonly verified_by: string | null;
  readonly checklist: readonly DvChecklistItem[];
}

export interface OnboardingQaItem {
  readonly id: string;
  readonly question: string;
  readonly expected_concepts: readonly string[];
  readonly follow_up_prompt: string;
  readonly reference_answer: string;
  readonly source_adr: string;
}

export interface GraphNode {
  readonly id: string;
  readonly kind: NodeKind;
  readonly label: string;
  readonly subsystem: string | null;
  readonly status_halo: StatusHalo;
  readonly superseded: boolean;
  readonly superseded_by: string | null;
  readonly downstream_count: number;
  readonly summary: string;
  readonly quantitative_rationale: string;
  readonly files: readonly string[];
  readonly dv_status: DvStatus | null;
  readonly onboarding_qa: readonly OnboardingQaItem[];
}

export interface GraphEdge {
  readonly source: string;
  readonly target: string;
  readonly relation: EdgeRelation;
}

export interface GraphIndex {
  readonly schema_version: string;
  readonly generated_at: string;
  readonly project_name: string;
  readonly target_milestone: string;
  readonly llm_model: string;
  readonly subsystems: readonly string[];
  readonly nodes: readonly GraphNode[];
  readonly edges: readonly GraphEdge[];
}

export type GraphLoadState =
  | { readonly kind: "loading" }
  | { readonly kind: "ready"; readonly graph: GraphIndex }
  | { readonly kind: "error"; readonly message: string };

export type ActiveTab = "bubble-map" | "onboarding";

export type HaloFilter = "all" | "blue" | "red" | "green";

export interface FilterState {
  readonly halo: HaloFilter;
  readonly subsystem: string;
  readonly hideSuperseded: boolean;
}

export interface QuizEvaluationResult {
  readonly mastered: boolean;
  readonly matchedConcepts: readonly string[];
  readonly missingConcepts: readonly string[];
  readonly followUpPrompt: string;
  readonly source: "gemini" | "offline";
}

declare global {
  interface Window {
    __titanErrors: string[];
  }
}
