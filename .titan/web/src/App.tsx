import { useCallback, useEffect, useMemo, useState } from "react";
import type { ActiveTab, FilterState, GraphLoadState } from "./types";
import { parseGraphIndex } from "./lib/parseGraph";
import { selectVisibleGraph } from "./lib/graphSelectors";
import { FilterBar } from "./components/FilterBar";
import { BubbleMap } from "./components/BubbleMap";
import { DetailDrawer } from "./components/DetailDrawer";
import { OnboardingPanel } from "./components/OnboardingPanel";
import { SettingsModal } from "./components/SettingsModal";

const SESSION_STORAGE_API_KEY = "titan_gemini_api_key";

function readSessionApiKey(): string {
  try {
    return window.sessionStorage.getItem(SESSION_STORAGE_API_KEY) ?? "";
  } catch {
    return "";
  }
}

function writeSessionApiKey(value: string): void {
  try {
    if (value.trim().length === 0) {
      window.sessionStorage.removeItem(SESSION_STORAGE_API_KEY);
    } else {
      window.sessionStorage.setItem(SESSION_STORAGE_API_KEY, value);
    }
  } catch {
    void 0;
  }
}

export function App() {
  const [loadState, setLoadState] = useState<GraphLoadState>({ kind: "loading" });
  const [activeTab, setActiveTab] = useState<ActiveTab>("bubble-map");
  const [filters, setFilters] = useState<FilterState>({
    halo: "all",
    subsystem: "ALL",
    hideSuperseded: false,
  });
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [isSettingsOpen, setIsSettingsOpen] = useState<boolean>(false);
  const [apiKey, setApiKey] = useState<string>(() => readSessionApiKey());

  useEffect(() => {
    let cancelled = false;
    const loadGraph = async (): Promise<void> => {
      try {
        const response = await fetch("./graph-index.json");
        if (!response.ok) {
          throw new Error(`HTTP ${response.status} loading ./graph-index.json`);
        }
        const rawJson: unknown = await response.json();
        const parsed = parseGraphIndex(rawJson);
        if (!cancelled) {
          document.title = `${parsed.project_name} - ${parsed.target_milestone}`;
          setLoadState({ kind: "ready", graph: parsed });
        }
      } catch (err) {
        if (!cancelled) {
          const message = err instanceof Error ? err.message : "Failed to load graph-index.json";
          setLoadState({ kind: "error", message });
        }
      }
    };
    void loadGraph();
    return () => {
      cancelled = true;
    };
  }, []);

  const handleApiKeyChange = useCallback((nextKey: string) => {
    setApiKey(nextKey);
    writeSessionApiKey(nextKey);
  }, []);

  const visibleSlice = useMemo(() => {
    if (loadState.kind !== "ready") {
      return {
        visibleNodes: [],
        visibleNodeIds: new Set<string>(),
        visibleLinks: [],
      };
    }
    return selectVisibleGraph({
      graph: loadState.graph,
      filters,
    });
  }, [loadState, filters]);

  useEffect(() => {
    if (selectedNodeId !== null && !visibleSlice.visibleNodeIds.has(selectedNodeId)) {
      setSelectedNodeId(null);
    }
  }, [selectedNodeId, visibleSlice.visibleNodeIds]);

  const effectiveSelectedNodeId =
    selectedNodeId !== null && visibleSlice.visibleNodeIds.has(selectedNodeId)
      ? selectedNodeId
      : null;

  const selectedNode = useMemo(() => {
    if (effectiveSelectedNodeId === null) {
      return null;
    }
    return visibleSlice.visibleNodes.find((node) => node.id === effectiveSelectedNodeId) ?? null;
  }, [effectiveSelectedNodeId, visibleSlice.visibleNodes]);

  if (loadState.kind === "loading") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-slate-950 p-6 text-slate-300">
        <div className="text-sm font-medium">Loading architecture graph index...</div>
      </main>
    );
  }

  if (loadState.kind === "error") {
    return (
      <main className="flex min-h-screen items-center justify-center bg-slate-950 p-6">
        <div className="max-w-lg rounded-xl border border-red-500/40 bg-red-500/10 p-6 text-sm text-red-200">
          <h1 className="text-base font-bold text-red-100">Unable to Load Graph Index</h1>
          <p className="mt-2">{loadState.message}</p>
        </div>
      </main>
    );
  }

  const { graph } = loadState;
  const hasLiveKey = apiKey.trim().length > 0;
  const llmModeLabel = hasLiveKey
    ? `Live Gemini (${graph.llm_model})`
    : "Offline ADR Q&A Bank";

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-900/95">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-4 py-3.5 sm:px-6">
          <div>
            <div className="flex flex-wrap items-center gap-2.5">
              <h1 className="text-lg font-bold tracking-tight text-white">
                {graph.project_name}
              </h1>
              <span className="rounded-full border border-indigo-500/40 bg-indigo-500/15 px-2.5 py-0.5 text-xs font-medium text-indigo-200">
                {graph.target_milestone}
              </span>
            </div>
            <p className="mt-0.5 text-xs text-slate-400">
              Engineering Memory, RTL-to-DV Handoff &amp; Socratic Onboarding Graph
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            <nav aria-label="Primary view mode" className="inline-flex rounded-lg border border-slate-800 bg-slate-950 p-1">
              <button
                type="button"
                data-testid="tab-bubble-map"
                onClick={() => setActiveTab("bubble-map")}
                className={`rounded-md px-3 py-1.5 text-xs font-semibold transition ${
                  activeTab === "bubble-map"
                    ? "bg-sky-500 text-slate-950"
                    : "text-slate-300 hover:text-white"
                }`}
              >
                Bubble Map
              </button>
              <button
                type="button"
                data-testid="tab-onboarding"
                onClick={() => setActiveTab("onboarding")}
                className={`rounded-md px-3 py-1.5 text-xs font-semibold transition ${
                  activeTab === "onboarding"
                    ? "bg-sky-500 text-slate-950"
                    : "text-slate-300 hover:text-white"
                }`}
              >
                Onboarding Mode
              </button>
            </nav>

            <span
              data-testid="llm-mode-badge"
              className={`rounded-full border px-3 py-1 text-xs font-medium ${
                hasLiveKey
                  ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-200"
                  : "border-slate-700 bg-slate-800 text-slate-300"
              }`}
            >
              {llmModeLabel}
            </span>

            <button
              type="button"
              data-testid="open-settings"
              onClick={() => setIsSettingsOpen(true)}
              className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:border-slate-500 hover:text-white"
            >
              Settings
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl space-y-4 px-4 py-5 sm:px-6">
        {activeTab === "bubble-map" ? (
          <>
            <FilterBar
              filters={filters}
              subsystems={graph.subsystems}
              visibleCount={visibleSlice.visibleNodes.length}
              totalCount={graph.nodes.length}
              onChangeFilters={(nextFilters) => {
                setFilters(nextFilters);
              }}
            />

            <BubbleMap
              visibleNodes={visibleSlice.visibleNodes}
              visibleLinks={visibleSlice.visibleLinks}
              subsystems={graph.subsystems}
              selectedNodeId={effectiveSelectedNodeId}
              onSelectNode={setSelectedNodeId}
            />

            <DetailDrawer
              node={selectedNode}
              onClose={() => setSelectedNodeId(null)}
            />
          </>
        ) : (
          <OnboardingPanel graph={graph} apiKey={apiKey} />
        )}
      </main>

      <SettingsModal
        isOpen={isSettingsOpen}
        apiKey={apiKey}
        llmModel={graph.llm_model}
        onChangeApiKey={handleApiKeyChange}
        onClose={() => {
          writeSessionApiKey(apiKey);
          setIsSettingsOpen(false);
        }}
      />
    </div>
  );
}
