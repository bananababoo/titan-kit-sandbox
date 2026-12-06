export interface SettingsModalProps {
  readonly isOpen: boolean;
  readonly apiKey: string;
  readonly llmModel: string;
  readonly onChangeApiKey: (nextKey: string) => void;
  readonly onClose: () => void;
}

export function SettingsModal({
  isOpen,
  apiKey,
  llmModel,
  onChangeApiKey,
  onClose,
}: SettingsModalProps) {
  if (!isOpen) {
    return null;
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="settings-modal-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4"
    >
      <div className="w-full max-w-md rounded-xl border border-slate-700 bg-slate-900 p-6 shadow-2xl">
        <h2 id="settings-modal-title" className="text-base font-semibold text-white">
          Socratic LLM Settings
        </h2>
        <p className="mt-1.5 text-xs leading-relaxed text-slate-400">
          Provide an optional <code className="text-slate-200">GEMINI_API_KEY</code> for live Socratic evaluation using{" "}
          <code className="text-sky-300">{llmModel}</code>. Keys stay in browser{" "}
          <code className="text-slate-200">sessionStorage</code> for this tab only and fall back automatically to the pre-compiled ADR Q&amp;A bank when empty.
        </p>

        <div className="mt-4">
          <label
            htmlFor="gemini-api-key-field"
            className="block text-xs font-medium text-slate-300"
          >
            GEMINI_API_KEY (sessionStorage only)
          </label>
          <input
            id="gemini-api-key-field"
            type="password"
            data-testid="gemini-api-key-input"
            value={apiKey}
            onChange={(event) => onChangeApiKey(event.target.value)}
            placeholder="AIza..."
            autoComplete="off"
            className="mt-1.5 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 placeholder-slate-500 focus:border-sky-500 focus:outline-none"
          />
        </div>

        <div className="mt-5 flex items-center justify-between gap-3">
          <button
            type="button"
            onClick={() => onChangeApiKey("")}
            className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-600 hover:text-white"
          >
            Clear Key
          </button>

          <button
            type="button"
            data-testid="close-settings"
            onClick={onClose}
            className="rounded-lg bg-sky-500 px-4 py-1.5 text-xs font-semibold text-slate-950 transition hover:bg-sky-400"
          >
            Save &amp; Close
          </button>
        </div>
      </div>
    </div>
  );
}
