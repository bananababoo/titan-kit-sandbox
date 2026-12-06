import type {
  GraphIndex,
  GraphNode,
  OnboardingQaItem,
  QuizEvaluationResult,
} from "../types";

export const QUIZ_QUESTION_COUNT = 5;

export function selectOnboardingTargets(graph: GraphIndex): GraphNode[] {
  return graph.nodes.filter((node) => node.kind === "subsystem" || node.kind === "adr");
}

export function hasOnboardingQuestions(graph: GraphIndex): boolean {
  return graph.nodes.some(
    (node) => (node.kind === "subsystem" || node.kind === "adr") && node.onboarding_qa.length > 0,
  );
}

function normalizeQuestionKey(question: string): string {
  return question.toLowerCase().replace(/\s+/g, " ").trim();
}

export function buildOnboardingQuiz(args: {
  readonly graph: GraphIndex;
  readonly targetNodeId: string;
}): OnboardingQaItem[] {
  const { graph, targetNodeId } = args;
  const targetNode = graph.nodes.find((node) => node.id === targetNodeId);
  if (!targetNode) {
    return [];
  }

  const collected: OnboardingQaItem[] = [];
  const seenIds = new Set<string>();
  const seenPrompts = new Set<string>();

  const appendPool = (items: readonly OnboardingQaItem[]): void => {
    for (const item of items) {
      if (collected.length >= QUIZ_QUESTION_COUNT) {
        return;
      }
      const promptKey = normalizeQuestionKey(item.question);
      if (seenIds.has(item.id) || seenPrompts.has(promptKey)) {
        continue;
      }
      seenIds.add(item.id);
      seenPrompts.add(promptKey);
      collected.push(item);
    }
  };

  appendPool(targetNode.onboarding_qa);

  if (collected.length < QUIZ_QUESTION_COUNT && targetNode.subsystem !== null) {
    for (const node of graph.nodes) {
      if (
        node.id !== targetNode.id &&
        node.kind === "adr" &&
        !node.superseded &&
        node.subsystem === targetNode.subsystem
      ) {
        appendPool(node.onboarding_qa);
      }
    }
    for (const node of graph.nodes) {
      if (
        node.id !== targetNode.id &&
        node.kind === "subsystem" &&
        node.subsystem === targetNode.subsystem
      ) {
        appendPool(node.onboarding_qa);
      }
    }
  }

  if (collected.length < QUIZ_QUESTION_COUNT) {
    for (const node of graph.nodes) {
      if (node.id !== targetNode.id && node.kind === "adr" && !node.superseded) {
        appendPool(node.onboarding_qa);
      }
    }
  }

  if (collected.length < QUIZ_QUESTION_COUNT) {
    for (const node of graph.nodes) {
      if (node.id !== targetNode.id && (node.kind === "adr" || node.kind === "subsystem")) {
        appendPool(node.onboarding_qa);
      }
    }
  }

  if (collected.length === 0) {
    return [];
  }

  const baseCount = collected.length;
  let padIndex = 0;
  while (collected.length < QUIZ_QUESTION_COUNT) {
    const template = collected[padIndex % baseCount];
    if (!template) {
      break;
    }
    collected.push({
      ...template,
      id: `${template.id}-r${collected.length + 1}`,
    });
    padIndex += 1;
  }

  return collected.slice(0, QUIZ_QUESTION_COUNT);
}

function normalizeForMatch(text: string): string {
  return text.toLowerCase().replace(/\s+/g, " ").trim();
}

export function evaluateAnswerOffline(args: {
  readonly answer: string;
  readonly item: OnboardingQaItem;
}): QuizEvaluationResult {
  const { answer, item } = args;
  const normalizedAnswer = normalizeForMatch(answer);

  if (normalizedAnswer.length === 0) {
    return {
      mastered: false,
      matchedConcepts: [],
      missingConcepts: [...item.expected_concepts],
      followUpPrompt: item.follow_up_prompt,
      source: "offline",
    };
  }

  const matchedConcepts: string[] = [];
  const missingConcepts: string[] = [];

  for (const concept of item.expected_concepts) {
    const normalizedConcept = normalizeForMatch(concept);
    if (normalizedConcept.length > 0 && normalizedAnswer.includes(normalizedConcept)) {
      matchedConcepts.push(concept);
    } else {
      missingConcepts.push(concept);
    }
  }

  let mastered: boolean;
  if (item.expected_concepts.length === 0) {
    mastered = normalizedAnswer.length >= 10;
  } else if (item.expected_concepts.length === 1) {
    mastered = matchedConcepts.length >= 1;
  } else {
    mastered = matchedConcepts.length >= 2;
  }

  return {
    mastered,
    matchedConcepts,
    missingConcepts,
    followUpPrompt: item.follow_up_prompt,
    source: "offline",
  };
}
