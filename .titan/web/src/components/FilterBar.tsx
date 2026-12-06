import type { FilterState, HaloFilter } from "../types";

export interface FilterBarProps {
  readonly filters: FilterState;
  readonly subsystems: readonly string[];
  readonly visibleCount: number;
  readonly totalCount: number;
  readonly onChangeFilters: (next: FilterState) => void;
}

interface HaloChipSpec {
  readonly value: HaloFilter;
  readonly label: string;
  readonly testId: string;
  readonly dotClass: string;
}

const HALO_CHIPS: readonly HaloChipSpec[] = [
  {
    value: "all",
    label: "All",
    testId: "filter-all",
    dotClass: "bg-slate-300",
  },
  {
    value: "blue",
    label: "Needs DV (Blue)",
    testId: "filter-needs-dv",
    dotClass: "bg-blue-500",
  },
  {
    value: "red",
    label: "Bugs (Red)",
    testId: "filter-bugs",
    dotClass: "bg-red-500",
  },
  {
    value: "green",
    label: "Verified (Green)",
    testId: "filter-verified",
    dotClass: "bg-emerald-500",
  },
];

export function FilterBar({
  filters,
  subsystems,
  visibleCount,
  totalCount,
  onChangeFilters,
}: FilterBarProps) {
  return (
    <section
      aria-label="Graph anti-hairball filters"
      className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-800 bg-slate-900/90 px-4 py-3"
    >
      <div className="flex flex-wrap items-center gap-2">
        {HALO_CHIPS.map((chip) => {
          const isActive = filters.halo === chip.value;
          return (
            <button
              key={chip.value}
              type="button"
              data-testid={chip.testId}
              aria-pressed={isActive}
              onClick={() =>
                onChangeFilters({
                  ...filters,
                  halo: chip.value,
                })
              }
              className={`inline-flex items-center gap-2 rounded-full border px-3 py-1.5 text-xs font-medium transition ${
                isActive
                  ? "border-sky-400 bg-sky-500/20 text-sky-100"
                  : "border-slate-700 bg-slate-800/80 text-slate-300 hover:border-slate-600 hover:text-white"
              }`}
            >
              <span className={`h-2.5 w-2.5 rounded-full ${chip.dotClass}`} />
              <span>{chip.label}</span>
            </button>
          );
        })}
      </div>

      <div className="flex flex-wrap items-center gap-4">
        <label className="flex items-center gap-2 text-xs text-slate-300">
          <span className="font-medium text-slate-400">Subsystem</span>
          <select
            data-testid="subsystem-select"
            value={filters.subsystem}
            onChange={(event) =>
              onChangeFilters({
                ...filters,
                subsystem: event.target.value,
              })
            }
            className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-100 focus:border-sky-500 focus:outline-none"
          >
            <option value="ALL">All Subsystems</option>
            {subsystems.map((subsystem) => (
              <option key={subsystem} value={subsystem}>
                {subsystem}
              </option>
            ))}
          </select>
        </label>

        <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-slate-300">
          <input
            type="checkbox"
            data-testid="toggle-hide-superseded"
            checked={filters.hideSuperseded}
            onChange={(event) =>
              onChangeFilters({
                ...filters,
                hideSuperseded: event.target.checked,
              })
            }
            className="h-4 w-4 rounded border-slate-600 bg-slate-950 text-sky-500 focus:ring-sky-500"
          />
          <span>Hide superseded ADRs</span>
        </label>

        <span className="text-xs text-slate-400">
          Showing <strong className="text-slate-200">{visibleCount}</strong> of {totalCount} nodes
        </span>
      </div>
    </section>
  );
}
