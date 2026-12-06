import type { OnboardingQaItem, QuizEvaluationResult } from "../types";
import { evaluateAnswerOffline } from "./onboarding";

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stripJsonFence(rawText: string): string {
  const trimmed = rawText.trim();
  const fenceMatch = /^```(?:json)?\s*([\s\S]*?)\s*```$/i.exec(trimmed);
  if (fenceMatch && typeof fenceMatch[1] === "string") {
    return fenceMatch[1].trim();
  }
  return trimmed;
}

function sanitizeFollowUp(text: string, fallback: string): string {
  const singleLine = text
    .replace(/^\s*[-*•]\s+/gm, "")
    .replace(/\s+/g, " ")
    .trim();
  if (singleLine.length === 0) {
    return fallback;
  }
  const sentences = singleLine
    .split(/(?<=[.?!])\s+/)
    .map((part) => part.trim())
    .filter((part) => part.length > 0)
    .slice(0, 3);
  return sentences.length > 0 ? sentences.join(" ") : fallback;
}

function extractCandidateText(payload: unknown): string | null {
  if (!isPlainObject(payload)) {
    return null;
  }
  const candidates = payload["candidates"];
  if (!Array.isArray(candidates) || candidates.length === 0) {
    return null;
  }
  const firstCandidate: unknown = candidates[0];
  if (!isPlainObject(firstCandidate)) {
    return null;
  }
  const content = firstCandidate["content"];
  if (!isPlainObject(content)) {
    return null;
  }
  const parts = content["parts"];
  if (!Array.isArray(parts) || parts.length === 0) {
    return null;
  }
  const firstPart: unknown = parts[0];
  if (!isPlainObject(firstPart)) {
    return null;
  }
  const text = firstPart["text"];
  return typeof text === "string" ? text : null;
}

export async function evaluateAnswerWithGemini(args: {
  readonly apiKey: string;
  readonly model: string;
  readonly answer: string;
  readonly item: OnboardingQaItem;
}): Promise<QuizEvaluationResult | null> {
  const { apiKey, model, answer, item } = args;
  const trimmedKey = apiKey.trim();
  if (trimmedKey.length === 0) {
    return null;
  }
  if (answer.trim().length === 0) {
    return evaluateAnswerOffline({ answer, item });
  }

  const offlineCheck = evaluateAnswerOffline({ answer, item });
  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), 10000);

  const systemPrompt =
    "Evaluate the contributor's engineering answer strictly against the cited ADR facts. " +
    "Return JSON {\"mastered\": boolean, \"follow_up\": string}. " +
    "If mastered is false, write one direct 1 to 2 sentence Socratic follow-up question with zero praise, zero hedging, and zero bullet points.";

  const userPrompt = JSON.stringify({
    source_adr: item.source_adr,
    question: item.question,
    expected_concepts: item.expected_concepts,
    reference_answer: item.reference_answer,
    contributor_answer: answer,
  });

  try {
    const response = await fetch(endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "x-goog-api-key": trimmedKey,
      },
      body: JSON.stringify({
        systemInstruction: {
          parts: [{ text: systemPrompt }],
        },
        contents: [
          {
            role: "user",
            parts: [{ text: userPrompt }],
          },
        ],
        generationConfig: {
          temperature: 0.1,
          responseMimeType: "application/json",
        },
      }),
      signal: controller.signal,
    });

    if (!response.ok) {
      return null;
    }

    const rawPayload: unknown = await response.json();
    const candidateText = extractCandidateText(rawPayload);
    if (candidateText === null) {
      return null;
    }

    const parsedEval: unknown = JSON.parse(stripJsonFence(candidateText));
    if (!isPlainObject(parsedEval) || typeof parsedEval["mastered"] !== "boolean") {
      return null;
    }

    const mastered = parsedEval["mastered"];
    const rawFollowUp = typeof parsedEval["follow_up"] === "string" ? parsedEval["follow_up"] : "";

    return {
      mastered,
      matchedConcepts: offlineCheck.matchedConcepts,
      missingConcepts: offlineCheck.missingConcepts,
      followUpPrompt: sanitizeFollowUp(rawFollowUp, item.follow_up_prompt),
      source: "gemini",
    };
  } catch {
    return null;
  } finally {
    window.clearTimeout(timeoutId);
  }
}
