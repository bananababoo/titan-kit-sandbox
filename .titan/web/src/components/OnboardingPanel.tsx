import { useMemo, useRef, useState } from "react";
import type { GraphIndex, OnboardingQaItem } from "../types";
import { STATUS_HALO_HEX } from "../lib/graphSelectors";
import {
  QUIZ_QUESTION_COUNT,
  buildOnboardingQuiz,
  evaluateAnswerOffline,
  hasOnboardingQuestions,
  selectOnboardingTargets,
} from "../lib/onboarding";
import { evaluateAnswerWithGemini } from "../lib/geminiClient";

export interface OnboardingPanelProps {
  readonly graph: GraphIndex;
  readonly apiKey: string;
}

type QuestionAttemptStage =
  | { readonly kind: "initial" }
  | { readonly kind: "followup"; readonly followUpPrompt: string }
  | {
      readonly kind: "locked";
      readonly mastered: boolean;
      readonly attemptsUsed: 1 | 2;
      readonly evaluationSource: "gemini" | "offline";
    };

interface QuestionOutcome {
  readonly item: OnboardingQaItem;
  readonly mastered: boolean;
  readonly attemptsUsed: 1 | 2;
}

type QuizSessionState =
  | { readonly kind: "idle" }
  | {
      readonly kind: "active";
      readonly targetNodeId: string;
      readonly questions: readonly OnboardingQaItem[];
      readonly currentIndex: number;
      readonly stage: QuestionAttemptStage;
      readonly outcomes: readonly QuestionOutcome[];
    }
  | {
      readonly kind: "completed";
      readonly targetNodeId: string;
      readonly outcomes: readonly QuestionOutcome[];
    };

export function OnboardingPanel({ graph, apiKey }: OnboardingPanelProps) {
  const targets = useMemo(() => selectOnboardingTargets(graph), [graph]);
  const repoHasQuestions = useMemo(() => hasOnboardingQuestions(graph), [graph]);

  const [selectedNodeId, setSelectedNodeId] = useState<string>(
    () => targets[0]?.id ?? "",
  );
  const [session, setSession] = useState<QuizSessionState>({ kind: "idle" });
  const [answerDraft, setAnswerDraft] = useState<string>("");
  const [isEvaluating, setIsEvaluating] = useState<boolean>(false);
  const sessionTokenRef = useRef<number>(0);

  const effectiveSelectedNodeId = useMemo(() => {
    if (targets.some((node) => node.id === selectedNodeId)) {
      return selectedNodeId;
    }
    return targets[0]?.id ?? "";
  }, [targets, selectedNodeId]);

  const openNeedsDvNodes = useMemo(
    () =>
      graph.nodes.filter(
        (node) =>
          (node.kind === "adr" || node.kind === "block") &&
          node.status_halo === "blue" &&
          !node.superseded,
      ),
    [graph.nodes],
  );

  if (!repoHasQuestions || targets.length === 0) {
    return (
      <section
        data-testid="onboarding-empty-state"
        className="rounded-xl border border-slate-800 bg-slate-900/90 p-8 text-center"
      >
        <h2 className="text-lg font-semibold text-white">No ADRs Available for Onboarding</h2>
        <p className="mx-auto mt-2 max-w-xl text-sm text-slate-300">
          This repository does not have any compiled Architecture Decision Records yet. Merge an architectural PR or run dv_handoff.py and build_graph.py to populate ADR-grounded Socratic diagnostics.
        </p>
      </section>
    );
  }

  const startQuizForNode = (nodeId: string): void => {
    const questions = buildOnboardingQuiz({ graph, targetNodeId: nodeId });
    sessionTokenRef.current += 1;
    setIsEvaluating(false);
    setSelectedNodeId(nodeId);
    setAnswerDraft("");
    if (questions.length === 0) {
      setSession({ kind: "idle" });
      return;
    }
    setSession({
      kind: "active",
      targetNodeId: nodeId,
      questions,
      currentIndex: 0,
      stage: { kind: "initial" },
      outcomes: [],
    });
  };

  const handleSubmitAnswer = async (): Promise<void> => {
    if (session.kind !== "active" || session.stage.kind === "locked" || isEvaluating) {
      return;
    }
    const currentQuestion = session.questions[session.currentIndex];
    if (!currentQuestion) {
      return;
    }

    const requestToken = sessionTokenRef.current;
    setIsEvaluating(true);

    const geminiEval = await evaluateAnswerWithGemini({
      apiKey,
      model: graph.llm_model,
      answer: answerDraft,
      item: currentQuestion,
    });

    if (sessionTokenRef.current !== requestToken) {
      return;
    }

    const evaluation =
      geminiEval ??
      evaluateAnswerOffline({
        answer: answerDraft,
        item: currentQuestion,
      });

    setIsEvaluating(false);

    if (session.stage.kind === "initial") {
      if (evaluation.mastered) {
        const outcome: QuestionOutcome = {
          item: currentQuestion,
          mastered: true,
          attemptsUsed: 1,
        };
        setSession({
          ...session,
          stage: {
            kind: "locked",
            mastered: true,
            attemptsUsed: 1,
            evaluationSource: evaluation.source,
          },
          outcomes: [...session.outcomes, outcome],
        });
      } else {
        setSession({
          ...session,
          stage: {
            kind: "followup",
            followUpPrompt: evaluation.followUpPrompt,
          },
        });
      }
      return;
    }

    const secondAttemptOutcome: QuestionOutcome = {
      item: currentQuestion,
      mastered: evaluation.mastered,
      attemptsUsed: 2,
    };
    setSession({
      ...session,
      stage: {
        kind: "locked",
        mastered: evaluation.mastered,
        attemptsUsed: 2,
        evaluationSource: evaluation.source,
      },
      outcomes: [...session.outcomes, secondAttemptOutcome],
    });
  };

  const handleAdvanceQuestion = (): void => {
    if (session.kind !== "active" || session.stage.kind !== "locked") {
      return;
    }
    sessionTokenRef.current += 1;
    setAnswerDraft("");
    const nextIndex = session.currentIndex + 1;
    if (nextIndex >= session.questions.length) {
      setSession({
        kind: "completed",
        targetNodeId: session.targetNodeId,
        outcomes: session.outcomes,
      });
      return;
    }
    setSession({
      ...session,
      currentIndex: nextIndex,
      stage: { kind: "initial" },
    });
  };

  const activeTargetNode = targets.find(
    (node) =>
      node.id ===
      (session.kind === "idle" ? effectiveSelectedNodeId : session.targetNodeId),
  );

  return (
    <div className="space-y-6">
      <section className="rounded-xl border border-slate-800 bg-slate-900/90 p-5">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <h2 className="text-base font-semibold text-white">
              ADR-Grounded Socratic Onboarding
            </h2>
            <p className="mt-1 text-xs text-slate-400">
              Choose any subsystem or ADR directly to run a {QUIZ_QUESTION_COUNT}-question diagnostic grounded in repository design records.
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <select
              data-testid="onboarding-node-select"
              aria-label="Select subsystem or ADR for onboarding quiz"
              value={effectiveSelectedNodeId}
              onChange={(event) => setSelectedNodeId(event.target.value)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-slate-100 focus:border-sky-500 focus:outline-none"
            >
              {targets.map((node) => (
                <option key={node.id} value={node.id}>
                  [{node.kind.toUpperCase()}] {node.label}
                </option>
              ))}
            </select>

            <button
              type="button"
              data-testid="start-onboarding-quiz"
              onClick={() => startQuizForNode(effectiveSelectedNodeId)}
              className="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-sky-400"
            >
              Start 5-Question Quiz
            </button>
          </div>
        </div>

        <div className="mt-4 grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
          {targets.map((node) => {
            const isPicked =
              (session.kind !== "idle" ? session.targetNodeId : effectiveSelectedNodeId) ===
              node.id;
            return (
              <button
                key={node.id}
                type="button"
                data-testid={`onboarding-pick-${node.id}`}
                onClick={() => startQuizForNode(node.id)}
                className={`flex flex-col justify-between rounded-lg border p-3 text-left transition ${
                  isPicked
                    ? "border-sky-400 bg-sky-500/15 text-white"
                    : "border-slate-800 bg-slate-950/70 text-slate-200 hover:border-slate-700"
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-slate-300">
                    {node.kind}
                  </span>
                  <span
                    className="h-2.5 w-2.5 rounded-full"
                    style={{ backgroundColor: STATUS_HALO_HEX[node.status_halo] }}
                  />
                </div>
                <div className="mt-2 text-xs font-semibold leading-snug">{node.label}</div>
                <div className="mt-1 text-[11px] text-slate-400">
                  {node.onboarding_qa.length} direct ADR prompts
                </div>
              </button>
            );
          })}
        </div>
      </section>

      {session.kind === "active" && (() => {
        const currentQuestion = session.questions[session.currentIndex];
        if (!currentQuestion) {
          return null;
        }
        const isLocked = session.stage.kind === "locked";
        const isLastQuestion = session.currentIndex + 1 >= session.questions.length;

        return (
          <section className="rounded-xl border border-slate-800 bg-slate-900/95 p-6 shadow-lg">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 pb-3">
              <div className="flex items-center gap-3">
                <span
                  data-testid="quiz-progress"
                  className="rounded-full bg-sky-500/20 px-3 py-1 text-xs font-semibold text-sky-200"
                >
                  Question {session.currentIndex + 1} of {session.questions.length}
                </span>
                <span
                  data-testid="quiz-source-adr"
                  className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1 font-mono text-xs text-slate-200"
                >
                  {currentQuestion.source_adr}
                </span>
              </div>
              {activeTargetNode && (
                <span className="text-xs text-slate-400">
                  Topic: <strong className="text-slate-200">{activeTargetNode.label}</strong>
                </span>
              )}
            </div>

            <p
              data-testid="quiz-question"
              className="mt-4 text-base font-medium leading-relaxed text-white"
            >
              {currentQuestion.question}
            </p>

            {session.stage.kind === "followup" && (
              <div
                data-testid="quiz-followup"
                className="mt-4 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3.5 text-sm text-amber-200"
              >
                <span className="font-semibold">Follow-up (1 retry remaining): </span>
                {session.stage.followUpPrompt}
              </div>
            )}

            <div className="mt-4">
              <label htmlFor="quiz-answer-textarea" className="block text-xs font-medium text-slate-400">
                Engineering Response (cite concrete widths, cycle bounds, or handshake invariants)
              </label>
              <textarea
                id="quiz-answer-textarea"
                data-testid="quiz-answer-input"
                rows={4}
                value={answerDraft}
                disabled={isLocked || isEvaluating}
                onChange={(event) => setAnswerDraft(event.target.value)}
                placeholder="State the quantitative rationale, rejected trade-off, or reset behavior..."
                className="mt-1.5 w-full rounded-lg border border-slate-700 bg-slate-950 p-3 text-sm text-slate-100 placeholder-slate-500 focus:border-sky-500 focus:outline-none disabled:opacity-60"
              />
            </div>

            <div className="mt-4 flex flex-wrap items-center gap-3">
              <button
                type="button"
                data-testid="quiz-submit-answer"
                disabled={isLocked || isEvaluating}
                onClick={() => {
                  void handleSubmitAnswer();
                }}
                className="rounded-lg bg-emerald-500 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-emerald-400 disabled:cursor-not-allowed disabled:opacity-40"
              >
                {isEvaluating
                  ? "Evaluating..."
                  : session.stage.kind === "followup"
                    ? "Submit Follow-up Retry"
                    : "Submit Answer"}
              </button>

              {session.stage.kind === "locked" && (
                <button
                  type="button"
                  data-testid="quiz-next-button"
                  onClick={handleAdvanceQuestion}
                  className="rounded-lg bg-sky-500 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-sky-400"
                >
                  {isLastQuestion ? "View Mastery Score" : "Next Question"}
                </button>
              )}
            </div>

            {session.stage.kind === "locked" && (
              <div className="mt-5 space-y-2 rounded-lg border border-slate-800 bg-slate-950 p-4">
                <div className="flex items-center justify-between text-xs">
                  <span
                    className={`font-semibold ${
                      session.stage.mastered ? "text-emerald-400" : "text-amber-300"
                    }`}
                  >
                    {session.stage.mastered
                      ? `Mastered (1 / 1 pt, ${session.stage.attemptsUsed} attempt${session.stage.attemptsUsed > 1 ? "s" : ""})`
                      : "Recorded for review (0 / 1 pt after follow-up)"}
                  </span>
                  <span className="text-slate-400">
                    Evaluated via {session.stage.evaluationSource === "gemini" ? "Live Gemini" : "Offline ADR Concept Matcher"}
                  </span>
                </div>
                <div
                  data-testid="quiz-reference-answer"
                  className="text-sm leading-relaxed text-slate-200"
                >
                  <strong className="text-slate-100">Reference ({currentQuestion.source_adr}): </strong>
                  {currentQuestion.reference_answer}
                </div>
              </div>
            )}
          </section>
        );
      })()}

      {session.kind === "completed" && (() => {
        const masteredScore = session.outcomes.reduce(
          (acc, entry) => acc + (entry.mastered ? 1 : 0),
          0,
        );
        const missedAdrs = Array.from(
          new Set(
            session.outcomes
              .filter((entry) => !entry.mastered)
              .map((entry) => entry.item.source_adr),
          ),
        );
        const allCoveredAdrs = Array.from(
          new Set(session.outcomes.map((entry) => entry.item.source_adr)),
        );
        const recommendedAdrs = missedAdrs.length > 0 ? missedAdrs : allCoveredAdrs;

        return (
          <section
            data-testid="quiz-final-score"
            className="rounded-xl border border-slate-800 bg-slate-900/95 p-6 shadow-lg"
          >
            <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-4">
              <div>
                <span className="text-xs font-semibold uppercase tracking-wider text-sky-400">
                  Mastery Diagnostic Complete
                </span>
                <h3 className="mt-1 text-2xl font-bold text-white">
                  Mastery Score: {masteredScore} / {QUIZ_QUESTION_COUNT}
                </h3>
              </div>
              <button
                type="button"
                onClick={() => startQuizForNode(session.targetNodeId)}
                className="rounded-lg border border-slate-700 bg-slate-800 px-3.5 py-2 text-xs font-semibold text-slate-200 transition hover:border-slate-500"
              >
                Retake Diagnostic
              </button>
            </div>

            <div className="mt-4 space-y-2">
              {session.outcomes.map((entry, idx) => (
                <div
                  key={entry.item.id}
                  className="flex items-start justify-between gap-3 rounded-lg border border-slate-800 bg-slate-950/70 px-3.5 py-2.5 text-xs"
                >
                  <div>
                    <span className="font-mono text-slate-400">
                      Q{idx + 1} [{entry.item.source_adr}]
                    </span>{" "}
                    <span className="text-slate-200">{entry.item.question}</span>
                  </div>
                  <span
                    className={`shrink-0 font-semibold ${
                      entry.mastered ? "text-emerald-400" : "text-amber-300"
                    }`}
                  >
                    {entry.mastered ? "1 / 1 Mastered" : "0 / 1 Review"}
                  </span>
                </div>
              ))}
            </div>

            <div className="mt-5 grid grid-cols-1 gap-4 md:grid-cols-2">
              <div className="rounded-lg border border-slate-800 bg-slate-950 p-4">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Recommended ADRs to Review
                </h4>
                <ul className="mt-2 space-y-1 text-xs text-slate-200">
                  {recommendedAdrs.map((adrId) => (
                    <li key={adrId} className="font-mono text-sky-300">
                      {adrId}
                    </li>
                  ))}
                </ul>
              </div>

              <div className="rounded-lg border border-slate-800 bg-slate-950 p-4">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Open Needs-DV Handoffs ({openNeedsDvNodes.length})
                </h4>
                {openNeedsDvNodes.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-400">
                    All tracked blocks currently have DV signoff or active bug triage.
                  </p>
                ) : (
                  <ul className="mt-2 space-y-1 text-xs text-slate-200">
                    {openNeedsDvNodes.map((node) => (
                      <li key={node.id}>
                        <span className="font-semibold text-blue-300">{node.label}</span>
                        {node.dv_status !== null && (
                          <span className="ml-1.5 font-mono text-slate-400">
                            ({node.dv_status.dv_id}, author: {node.dv_status.rtl_author})
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          </section>
        );
      })()}
    </div>
  );
}
