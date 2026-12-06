import { useEffect, useState } from "react";
import type { GraphNode } from "../types";
import {
  STATUS_HALO_HEX,
  STATUS_HALO_LABEL,
  formatNodeCsv,
  formatNodeMarkdown,
} from "../lib/graphSelectors";

export interface DetailDrawerProps {
  readonly node: GraphNode | null;
  readonly onClose: () => void;
}

interface CopyFeedbackState {
  readonly status: string;
  readonly payload: string;
}

export function DetailDrawer({ node, onClose }: DetailDrawerProps) {
  const [copyState, setCopyState] = useState<CopyFeedbackState>({
    status: "",
    payload: "",
  });

  const currentNodeId = node?.id ?? null;
  useEffect(() => {
    setCopyState({ status: "", payload: "" });
  }, [currentNodeId]);

  if (node === null) {
    return null;
  }

  const writeClipboardSafe = async (payload: string, label: string): Promise<void> => {
    try {
      if (
        typeof navigator !== "undefined" &&
        navigator.clipboard &&
        typeof navigator.clipboard.writeText === "function"
      ) {
        await navigator.clipboard.writeText(payload);
      }
    } catch {
      void 0;
    }
    setCopyState({
      status: label,
      payload,
    });
  };

  const haloColor = STATUS_HALO_HEX[node.status_halo];

  return (
    <aside
      data-testid="detail-drawer"
      aria-label="Selected node details"
      className="rounded-xl border border-slate-800 bg-slate-900/95 p-5 shadow-lg"
    >
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-800 pb-4">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded bg-slate-800 px-2 py-0.5 text-xs font-semibold uppercase tracking-wide text-slate-200">
              {node.kind}
            </span>
            <span
              className="inline-flex items-center gap-1.5 rounded-full border border-slate-700 bg-slate-950 px-2.5 py-0.5 text-xs font-medium text-slate-200"
            >
              <span
                className="h-2.5 w-2.5 rounded-full"
                style={{ backgroundColor: haloColor }}
              />
              {STATUS_HALO_LABEL[node.status_halo]} ({node.status_halo})
            </span>
            <span className="text-xs text-slate-400">
              Subsystem: <strong className="text-slate-200">{node.subsystem ?? "Root Milestone"}</strong>
            </span>
            {node.superseded && (
              <span className="rounded bg-amber-500/20 px-2 py-0.5 text-xs font-medium text-amber-300">
                Superseded{node.superseded_by ? ` by ${node.superseded_by}` : ""}
              </span>
            )}
          </div>
          <h2 className="mt-2 text-lg font-bold text-white">{node.label}</h2>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="copy-markdown"
            onClick={() => {
              void writeClipboardSafe(formatNodeMarkdown(node), "Copied Markdown");
            }}
            className="rounded-lg border border-sky-500/40 bg-sky-500/15 px-3 py-1.5 text-xs font-semibold text-sky-200 transition hover:bg-sky-500/25"
          >
            Copy Markdown
          </button>
          <button
            type="button"
            data-testid="copy-csv"
            onClick={() => {
              void writeClipboardSafe(formatNodeCsv(node), "Copied CSV");
            }}
            className="rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs font-semibold text-emerald-200 transition hover:bg-emerald-500/25"
          >
            Copy CSV
          </button>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-300 transition hover:border-slate-600 hover:text-white"
          >
            Close
          </button>
        </div>
      </div>

      <div className="mt-2 min-h-[20px]">
        <span
          data-testid="copy-status"
          data-copied-payload={copyState.payload}
          className="text-xs font-medium text-emerald-300"
        >
          {copyState.status}
        </span>
      </div>

      <div className="mt-3 grid grid-cols-1 gap-5 lg:grid-cols-3">
        <div className="space-y-4 lg:col-span-2">
          <div>
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
              Architectural Summary
            </h3>
            <p className="mt-1 text-sm leading-relaxed text-slate-200">{node.summary}</p>
          </div>

          <div>
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
              Quantitative Rationale
            </h3>
            <p className="mt-1 text-sm leading-relaxed text-slate-200">
              {node.quantitative_rationale}
            </p>
          </div>

          <div data-testid="detail-files">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
              Linked Source &amp; Verification Files ({node.files.length})
            </h3>
            {node.files.length === 0 ? (
              <p className="mt-1 text-xs text-slate-400">
                No leaf source files directly attached to this aggregate node.
              </p>
            ) : (
              <ul className="mt-1.5 flex flex-wrap gap-2">
                {node.files.map((filePath) => (
                  <li
                    key={filePath}
                    className="rounded-md border border-slate-700 bg-slate-950 px-2.5 py-1 font-mono text-xs text-sky-200"
                  >
                    {filePath}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>

        <div
          data-testid="detail-dv-checklist"
          className="rounded-lg border border-slate-800 bg-slate-950/80 p-4"
        >
          <h3 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
            DV Handoff &amp; Two-Key Signoff
          </h3>
          {node.dv_status === null ? (
            <p className="mt-2 text-xs text-slate-400">
              No direct DV-XXXX packet attached to this node. Select an ADR or hardware block node to inspect Break-This verification items.
            </p>
          ) : (
            <div className="mt-2 space-y-3 text-xs">
              <div className="space-y-1 rounded border border-slate-800 bg-slate-900 p-2.5 text-slate-300">
                <div>
                  <span className="text-slate-400">Packet:</span>{" "}
                  <strong className="text-white">{node.dv_status.dv_id}</strong>{" "}
                  <span className="text-slate-400">({node.dv_status.issue_state})</span>
                </div>
                <div>
                  <span className="text-slate-400">RTL Author:</span>{" "}
                  <span className="font-mono text-amber-200">{node.dv_status.rtl_author}</span>
                </div>
                <div>
                  <span className="text-slate-400">Verified By:</span>{" "}
                  <span className="font-mono text-emerald-300">
                    {node.dv_status.verified_by ?? "Pending independent DV verifier"}
                  </span>
                </div>
              </div>

              <ul className="space-y-1.5">
                {node.dv_status.checklist.map((item, index) => (
                  <li
                    key={`${node.dv_status?.dv_id ?? "dv"}-${index}`}
                    className="flex items-start gap-2 leading-snug text-slate-200"
                  >
                    <span
                      className={`font-mono font-semibold ${
                        item.done ? "text-emerald-400" : "text-sky-400"
                      }`}
                    >
                      {item.done ? "[x]" : "[ ]"}
                    </span>
                    <span>{item.text}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>
    </aside>
  );
}
