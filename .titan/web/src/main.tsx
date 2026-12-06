import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import "./index.css";

function formatDiagnosticValue(value: unknown): string {
  if (value instanceof Error) {
    return value.message;
  }
  if (typeof value === "string") {
    return value;
  }
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

window.__titanErrors = [];

window.addEventListener("error", (event: ErrorEvent) => {
  const detail = event.error instanceof Error ? event.error.message : event.message;
  window.__titanErrors.push(`error: ${detail}`);
});

window.addEventListener("unhandledrejection", (event: PromiseRejectionEvent) => {
  const detail = formatDiagnosticValue(event.reason);
  window.__titanErrors.push(`unhandledrejection: ${detail}`);
});

const nativeConsoleError = console.error.bind(console);
console.error = (...args: unknown[]): void => {
  const summary = args.map(formatDiagnosticValue).join(" ");
  window.__titanErrors.push(`console.error: ${summary}`);
  nativeConsoleError(...args);
};

const rootElement = document.getElementById("root");
if (!rootElement) {
  throw new Error("Missing #root mount element in index.html");
}

createRoot(rootElement).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
