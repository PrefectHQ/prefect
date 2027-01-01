import {
	useQuery,
	useQueryClient,
	useSuspenseQueries,
} from "@tanstack/react-query";
import type { ErrorComponentProps } from "@tanstack/react-router";
import { createFileRoute, redirect } from "@tanstack/react-router";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { categorizeError } from "@/api/error-utils";
import {
	buildCountFlowRunsQuery,
	buildFlowRunHistoryRelativeQuery,
	buildPaginateFlowRunsRelativeQuery,
	type FlowRunHistoryFilter,
	type FlowRunsPaginateFilter,
} from "@/api/flow-runs";
import {
	buildCountTaskRunsQuery,
	buildGetFlowRunsTaskRunsCountQuery,
	buildPaginateTaskRunsRelativeQuery,
	type TaskRunsPaginateFilter,
} from "@/api/task-runs";
import {
	DATE_RANGE_PRESETS,
	type DateRangeUrlState,
	type PaginationState,
	SORT_FILTERS,
	type SortFilters,
	urlStateToDateRangeValue,
} from "@/components/flow-runs/flow-runs-list";
import {
	buildStateFilter,
	parseStateNames,
	STATE_TYPES,
} from "@/components/flow-runs/flow-runs-list/flow-runs-filters/state-filter-utils";
import { RunsPage } from "@/components/runs/runs-page";
import {
	defaultFilterSearch,
	useRunsSavedFilters,
} from "@/components/runs/use-runs-saved-filters";
import {
	TASK_RUN_SORT_FILTERS,
	type TaskRunSortFilters,
} from "@/components/task-runs/task-runs-list";
import { mapValueToRange } from "@/components/ui/date-range-select";
import { PrefectLoading } from "@/components/ui/loading";
import { RouteErrorState } from "@/components/ui/route-error-state";
import { useLocalStorage } from "@/hooks/use-local-storage";
import { usePageTitle } from "@/hooks/use-page-title";
import { useRunsFilters } from "@/hooks/use-runs-filters";
import { convertLegacyRunsSearch } from "./-legacy-search";

export const searchParams = z.object({
	tab: z.enum(["flow-runs", "task-runs"]).optional().default("flow-runs"),
	// Flow runs pagination params
	page: z.number().int().positive().optional().default(1).catch(1),
	limit: z.number().int().positive().optional().catch(undefined),
	sort: z.enum(SORT_FILTERS).optional().default("START_TIME_DESC"),
	"hide-subflows": z.boolean().optional().default(false),
	"flow-run-search": z.string().optional().default(""),
	state: z
		.union([z.string(), z.array(z.string())])
		.optional()
		.default(""),
	"state-types": z.array(z.enum(STATE_TYPES)).optional(),
	flows: z.string().optional().default(""),
	deployments: z.string().optional().default(""),
	"work-pools": z.string().optional().default(""),
	tags: z
		.union([z.string(), z.array(z.string())])
		.optional()
		.default(""),
	// V1 filters apply to each run itself, not always the parent flow.
	legacyRuns: z.boolean().optional(),
	spanSeconds: z.number().optional(),
	range: z.enum(DATE_RANGE_PRESETS).optional(),
	start: z.string().optional(),
	end: z.string().optional(),
	// Task runs pagination params
	"task-runs-page": z.number().int().positive().optional().default(1).catch(1),
	"task-runs-limit": z.number().int().positive().optional().catch(undefined),
	"task-runs-sort": z
		.enum(TASK_RUN_SORT_FILTERS)
		.optional()
		.default("EXPECTED_START_TIME_DESC"),
	"task-run-search": z.string().optional().default(""),
});

type SearchParams = z.infer<typeof searchParams>;

// Helper to get date range from search params
const getDateRangeFilter = (
	search?: Partial<SearchParams>,
): { after_?: string; before_?: string } | undefined => {
	if (!search) return undefined;

	const dateRangeUrlState: DateRangeUrlState = {
		spanSeconds: search.spanSeconds,
		range: search.range,
		start: search.start,
		end: search.end,
	};

	const dateRangeValue = urlStateToDateRangeValue(dateRangeUrlState);
	if (!dateRangeValue) return undefined;

	const range = mapValueToRange(dateRangeValue);
	if (!range) return undefined;

	return {
		after_: range.startDate.toISOString(),
		before_: range.endDate.toISOString(),
	};
};

// Helper to parse flows string to array of flow IDs
const parseFlowsFilter = (flowsString: string): string[] => {
	if (!flowsString) return [];
	return flowsString.split(",").filter((s) => s.trim().length > 0);
};

// Helper to parse deployments string to array of deployment IDs
const parseDeploymentsFilter = (deploymentsString: string): string[] => {
	if (!deploymentsString) return [];
	return deploymentsString.split(",").filter((s) => s.trim().length > 0);
};

// Helper to parse work pools string to array of work pool names
const parseWorkPoolsFilter = (workPoolsString: string): string[] => {
	if (!workPoolsString) return [];
	return workPoolsString.split(",").filter((s) => s.trim().length > 0);
};

function flowRunTagsAndDates(search?: Partial<SearchParams>) {
	const tags = parseStateNames(search?.tags);
	const dates = getDateRangeFilter(search);
	return {
		...(tags.length && {
			tags: {
				operator: "and_" as const,
				...(search?.legacyRuns ? { all_: tags } : { any_: tags }),
			},
		}),
		...(dates &&
			(search?.legacyRuns
				? { start_time: dates }
				: { expected_start_time: dates })),
	};
}

export const buildPaginationBody = (
	search?: Partial<SearchParams>,
): FlowRunsPaginateFilter => {
	const hideSubflows = search?.["hide-subflows"];
	const flowRunSearch = search?.["flow-run-search"];
	const stateFilter = buildStateFilter(
		parseStateNames(search?.state),
		search?.["state-types"],
	);
	const flowsFilter = parseFlowsFilter(search?.flows ?? "");
	const deploymentsFilter = parseDeploymentsFilter(search?.deployments ?? "");
	const workPoolsFilter = parseWorkPoolsFilter(search?.["work-pools"] ?? "");
	const tagsAndDates = flowRunTagsAndDates(search);

	const flowIds = flowsFilter.length > 0 ? flowsFilter : undefined;
	const deploymentIds =
		deploymentsFilter.length > 0 ? deploymentsFilter : undefined;
	const workPoolNames =
		workPoolsFilter.length > 0 ? workPoolsFilter : undefined;

	// Build flow_runs filter only if we have filters to apply
	const hasFilters =
		hideSubflows ||
		flowRunSearch ||
		stateFilter ||
		flowIds ||
		deploymentIds ||
		Object.keys(tagsAndDates).length > 0;
	const flowRunsFilter = hasFilters
		? {
				operator: "and_" as const,
				...(hideSubflows && {
					parent_task_run_id: { operator: "and_" as const, is_null_: true },
				}),
				...(flowRunSearch && {
					name: { like_: flowRunSearch },
				}),
				...(stateFilter && { state: stateFilter }),
				...tagsAndDates,
			}
		: undefined;

	// Build flows filter for filtering by flow_id
	const flowsFilterBody = flowIds
		? { operator: "and_" as const, id: { any_: flowIds } }
		: undefined;

	// Build deployments filter for filtering by deployment_id
	const deploymentsFilterBody = deploymentIds
		? { operator: "and_" as const, id: { any_: deploymentIds } }
		: undefined;

	// Build work_pools filter for filtering by work pool name
	const workPoolsFilterBody = workPoolNames
		? { operator: "and_" as const, name: { any_: workPoolNames } }
		: undefined;

	return {
		page: search?.page ?? 1,
		limit: search?.limit ?? 100,
		sort: search?.sort ?? "START_TIME_DESC",
		flow_runs: flowRunsFilter,
		flows: flowsFilterBody,
		deployments: deploymentsFilterBody,
		work_pools: workPoolsFilterBody,
	};
};

// Keyed on the range as written, not its dates: those change every second, and
// each new key starts a new query that drops this one's error or bypasses refetchInterval.
function relativeQueryKey(search: Partial<SearchParams>) {
	const { range, spanSeconds, ...rest } = search;
	const window = spanSeconds === undefined ? range : `span:${spanSeconds}`;
	return { rest, range: search.legacyRuns ? `v1:${window ?? ""}` : window };
}

const buildFlowRunsQuery = (search: Partial<SearchParams>) => {
	const { range, rest } = relativeQueryKey(search);
	return buildPaginateFlowRunsRelativeQuery(
		buildPaginationBody(rest),
		range,
		() => buildPaginationBody(search),
	);
};

const buildTaskRunsQuery = (search: Partial<SearchParams>) => {
	const { range, rest } = relativeQueryKey(search);
	return buildPaginateTaskRunsRelativeQuery(
		buildTaskRunsPaginationBody(rest),
		range,
		() => buildTaskRunsPaginationBody(search),
	);
};

const buildHistoryQuery = (search: Partial<SearchParams>) => {
	const { range, rest } = relativeQueryKey(search);
	return buildFlowRunHistoryRelativeQuery(buildHistoryFilter(rest), range, () =>
		buildHistoryFilter(search),
	);
};

export const buildTaskRunsPaginationBody = (
	search?: Partial<SearchParams>,
): TaskRunsPaginateFilter => {
	const taskRunSearch = search?.["task-run-search"];
	const stateFilter = buildStateFilter(
		parseStateNames(search?.state),
		search?.["state-types"],
	);
	const flowsFilter = parseFlowsFilter(search?.flows ?? "");
	const deploymentsFilter = parseDeploymentsFilter(search?.deployments ?? "");
	const tags = parseStateNames(search?.tags);
	const dates = getDateRangeFilter(search);
	const legacyFilters = search?.legacyRuns && (tags.length || dates);
	const taskRunsFilter =
		taskRunSearch || stateFilter || legacyFilters
			? {
					operator: "and_" as const,
					...(taskRunSearch && { name: { like_: taskRunSearch } }),
					...(stateFilter && { state: stateFilter }),
					...(legacyFilters &&
						tags.length > 0 && {
							tags: { operator: "and_" as const, all_: tags },
						}),
					...(legacyFilters && dates && { expected_start_time: dates }),
				}
			: undefined;

	// Only native V2 links filter tasks by parent flow tags and dates.
	const flowRunsFilter =
		!search?.legacyRuns && (tags.length || dates)
			? { operator: "and_" as const, ...flowRunTagsAndDates(search) }
			: undefined;

	// Build flows filter for filtering by flow_id
	const flowIds = flowsFilter.length > 0 ? flowsFilter : undefined;
	const flowsFilterBody = flowIds
		? { operator: "and_" as const, id: { any_: flowIds } }
		: undefined;

	// Build deployments filter for filtering by deployment_id
	const deploymentIds =
		deploymentsFilter.length > 0 ? deploymentsFilter : undefined;
	const deploymentsFilterBody = deploymentIds
		? { operator: "and_" as const, id: { any_: deploymentIds } }
		: undefined;

	// Note: work_pools filter is NOT supported by the task_runs/paginate endpoint

	return {
		page: search?.["task-runs-page"] ?? 1,
		limit: search?.["task-runs-limit"] ?? 100,
		sort: search?.["task-runs-sort"] ?? "EXPECTED_START_TIME_DESC",
		task_runs: taskRunsFilter,
		flow_runs: flowRunsFilter,
		flows: flowsFilterBody,
		deployments: deploymentsFilterBody,
	};
};

export const buildHistoryFilter = (
	search?: Partial<SearchParams>,
): FlowRunHistoryFilter => {
	const hideSubflows = search?.["hide-subflows"];
	const flowRunSearch = search?.["flow-run-search"];
	const stateFilter = buildStateFilter(
		parseStateNames(search?.state),
		search?.["state-types"],
	);
	const flowsFilter = parseFlowsFilter(search?.flows ?? "");
	const deploymentsFilter = parseDeploymentsFilter(search?.deployments ?? "");
	const workPoolsFilter = parseWorkPoolsFilter(search?.["work-pools"] ?? "");
	const tagsAndDates = flowRunTagsAndDates(search);

	const flowIds = flowsFilter.length > 0 ? flowsFilter : undefined;
	const deploymentIds =
		deploymentsFilter.length > 0 ? deploymentsFilter : undefined;
	const workPoolNames =
		workPoolsFilter.length > 0 ? workPoolsFilter : undefined;

	// Build flow_runs filter only if we have filters to apply
	const hasFilters =
		hideSubflows ||
		flowRunSearch ||
		stateFilter ||
		Object.keys(tagsAndDates).length > 0;
	const flowRunsFilter = hasFilters
		? {
				operator: "and_" as const,
				...(hideSubflows && {
					parent_task_run_id: { operator: "and_" as const, is_null_: true },
				}),
				...(flowRunSearch && {
					name: { like_: flowRunSearch },
				}),
				...(stateFilter && { state: stateFilter }),
				...tagsAndDates,
			}
		: undefined;

	// Build flows filter for filtering by flow_id
	const flowsFilterBody = flowIds
		? { operator: "and_" as const, id: { any_: flowIds } }
		: undefined;

	// Build deployments filter for filtering by deployment_id
	const deploymentsFilterBody = deploymentIds
		? { operator: "and_" as const, id: { any_: deploymentIds } }
		: undefined;

	// Build work_pools filter for filtering by work pool name
	const workPoolsFilterBody = workPoolNames
		? { operator: "and_" as const, name: { any_: workPoolNames } }
		: undefined;

	return {
		sort: "EXPECTED_START_TIME_DESC",
		limit: 1000,
		offset: 0,
		flow_runs: flowRunsFilter,
		flows: flowsFilterBody,
		deployments: deploymentsFilterBody,
		work_pools: workPoolsFilterBody,
	};
};

export const Route = createFileRoute("/runs/")({
	validateSearch: searchParams,
	component: function RouteComponent() {
		usePageTitle("Runs");
		const queryClient = useQueryClient();
		const search = Route.useSearch();
		const navigate = Route.useNavigate();

		// localStorage persistence for pagination limits (separate keys for flow runs and task runs)
		const [storedFlowRunsLimit, setStoredFlowRunsLimit] = useLocalStorage(
			"workspace-flow-runs-list-limit",
			100,
		);
		const [storedTaskRunsLimit, setStoredTaskRunsLimit] = useLocalStorage(
			"workspace-task-runs-list-limit",
			100,
		);

		// Track if we've done the initial URL sync to avoid re-running on every render
		const hasInitializedRef = useRef(false);

		// On mount - if URL limit is undefined (not explicitly set), use localStorage value
		useEffect(() => {
			if (hasInitializedRef.current) return;
			hasInitializedRef.current = true;

			const needsFlowRunsLimit = search.limit === undefined;
			const needsTaskRunsLimit = search["task-runs-limit"] === undefined;

			if (needsFlowRunsLimit || needsTaskRunsLimit) {
				void navigate({
					hash: true,
					to: ".",
					search: (prev) => ({
						...prev,
						...(needsFlowRunsLimit && { limit: storedFlowRunsLimit }),
						...(needsTaskRunsLimit && {
							"task-runs-limit": storedTaskRunsLimit,
						}),
					}),
					replace: true,
				});
			}
		}, [
			navigate,
			search.limit,
			search["task-runs-limit"],
			storedFlowRunsLimit,
			storedTaskRunsLimit,
		]);

		// When flow runs URL limit changes (user interaction), save to localStorage
		useEffect(() => {
			if (search.limit !== undefined && search.limit !== storedFlowRunsLimit) {
				setStoredFlowRunsLimit(search.limit);
			}
		}, [search.limit, storedFlowRunsLimit, setStoredFlowRunsLimit]);

		// When task runs URL limit changes (user interaction), save to localStorage
		useEffect(() => {
			if (
				search["task-runs-limit"] !== undefined &&
				search["task-runs-limit"] !== storedTaskRunsLimit
			) {
				setStoredTaskRunsLimit(search["task-runs-limit"]);
			}
		}, [
			search["task-runs-limit"],
			storedTaskRunsLimit,
			setStoredTaskRunsLimit,
		]);

		// Flow runs hooks
		const [pagination, onPaginationChange] = usePagination();
		const [sort, onSortChange] = useSort();
		const [hideSubflows, onHideSubflowsChange] = useHideSubflows();
		const [tab, onTabChange] = useTab();
		const [flowRunSearch, onFlowRunSearchChange] = useFlowRunSearch();
		// Consolidated filter state
		const {
			states: selectedStates,
			stateTypes: selectedStateTypes,
			flows: selectedFlows,
			deployments: selectedDeployments,
			workPools: selectedWorkPools,
			tags: selectedTags,
			dateRange,
			onStatesChange: onStateFilterChange,
			onStateTypesChange,
			onFlowsChange: onFlowFilterChange,
			onDeploymentsChange: onDeploymentFilterChange,
			onWorkPoolsChange: onWorkPoolFilterChange,
			onTagsChange: onTagsFilterChange,
			onDateRangeChange,
		} = useRunsFilters();
		// Task runs hooks
		const [taskRunsPagination, onTaskRunsPaginationChange] =
			useTaskRunsPagination();
		const [taskRunsSort, onTaskRunsSortChange] = useTaskRunsSort();
		const [taskRunSearch, onTaskRunSearchChange] = useTaskRunSearch();

		// Saved filters hook
		const {
			currentFilter,
			savedFiltersForMenu,
			onSelectFilter,
			onSaveFilter,
			onDeleteFilter,
			onSetDefault,
			onRemoveDefault,
			isSaveDialogOpen,
			closeSaveDialog,
			confirmSave,
		} = useRunsSavedFilters();

		// Use useSuspenseQueries for unfiltered count queries (stable keys, won't cause suspense on search change)
		// These are used to determine if the app has ANY runs at all (for empty state)
		const [{ data: flowRunsCountAll }, { data: taskRunsCountAll }] =
			useSuspenseQueries({
				queries: [buildCountFlowRunsQuery(), buildCountTaskRunsQuery()],
			});

		// Use useQuery for paginated flow runs to leverage placeholderData: keepPreviousData
		// This prevents the page from suspending when search/filter changes
		const {
			data: flowRunsPage,
			failureReason,
			errorUpdatedAt,
			dataUpdatedAt,
			refetch: refetchFlowRuns,
		} = useQuery(buildFlowRunsQuery(search));
		// Refetching a query that has never loaded clears its error, so keep
		// showing the last failure until runs load.
		const [lastFailure, setLastFailure] = useState(failureReason);
		if (failureReason && failureReason !== lastFailure) {
			setLastFailure(failureReason);
		}
		const flowRunsError =
			dataUpdatedAt === 0 && errorUpdatedAt > 0 && lastFailure
				? categorizeError(lastFailure, "Failed to load flow runs")
				: undefined;
		const retryFlowRuns = useCallback(
			() => void refetchFlowRuns(),
			[refetchFlowRuns],
		);

		// Use useQuery for paginated task runs to leverage placeholderData: keepPreviousData
		const { data: taskRunsPage } = useQuery(buildTaskRunsQuery(search));

		// Use useQuery for flow run history (scatter plot) to leverage placeholderData: keepPreviousData
		// This prevents the scatter plot from flickering when search/filter changes
		const { data: flowRunHistory } = useQuery(buildHistoryQuery(search));

		const flowRuns = flowRunsPage?.results ?? [];
		const taskRuns = taskRunsPage?.results ?? [];

		// Extract date range from search params for the scatter plot
		const scatterPlotDateRange = useMemo(() => {
			const dateRangeFilter = getDateRangeFilter(search);
			return {
				startDate: dateRangeFilter?.after_
					? new Date(dateRangeFilter.after_)
					: undefined,
				endDate: dateRangeFilter?.before_
					? new Date(dateRangeFilter.before_)
					: undefined,
			};
		}, [search]);

		// Prefetch task run counts for the current page's flow runs
		// This ensures the data is ready when FlowRunCard renders
		useEffect(() => {
			const flowRunIds = flowRuns.map((run) => run.id);
			if (flowRunIds.length > 0) {
				void queryClient.prefetchQuery(
					buildGetFlowRunsTaskRunsCountQuery(flowRunIds),
				);
			}
		}, [queryClient, flowRuns]);

		const onPrefetchPage = useCallback(
			(page: number) => {
				// Prefetch the page data, then chain prefetch of task run counts
				void (async () => {
					const pageData = await queryClient.ensureQueryData(
						buildFlowRunsQuery({ ...search, page }),
					);
					const flowRunIds = pageData?.results?.map((run) => run.id) ?? [];
					if (flowRunIds.length > 0) {
						void queryClient.prefetchQuery(
							buildGetFlowRunsTaskRunsCountQuery(flowRunIds),
						);
					}
				})();
			},
			[queryClient, search],
		);

		const onTaskRunsPrefetchPage = useCallback(
			(page: number) => {
				void queryClient.prefetchQuery(
					buildTaskRunsQuery({
						...search,
						"task-runs-page": page,
					}),
				);
			},
			[queryClient, search],
		);

		// Match V1 behavior: full route reset, clearing all filters across both tabs.
		// Preserve pagination limits since they are user preferences, not filters.
		const onClearFlowRunFilters = useCallback(() => {
			void navigate({
				to: ".",
				search: (prev) => ({
					tab: prev.tab,
					limit: prev.limit,
					"task-runs-limit": prev["task-runs-limit"],
				}),
				replace: true,
			});
		}, [navigate]);

		// Match V1 behavior: full route reset, clearing all filters across both tabs.
		// Preserve pagination limits since they are user preferences, not filters.
		const onClearTaskRunFilters = useCallback(() => {
			void navigate({
				to: ".",
				search: (prev) => ({
					tab: prev.tab,
					limit: prev.limit,
					"task-runs-limit": prev["task-runs-limit"],
				}),
				replace: true,
			});
		}, [navigate]);

		return (
			<RunsPage
				tab={tab}
				onTabChange={onTabChange}
				flowRunsCount={flowRunsPage?.count}
				taskRunsCount={taskRunsPage?.count ?? 0}
				hasAnyFlowRuns={(flowRunsCountAll ?? 0) > 0}
				hasAnyTaskRuns={(taskRunsCountAll ?? 0) > 0}
				flowRuns={flowRunsPage?.results}
				flowRunsPages={flowRunsPage?.pages ?? 0}
				flowRunsError={flowRunsError}
				onRetryFlowRuns={retryFlowRuns}
				pagination={pagination}
				onPaginationChange={onPaginationChange}
				onPrefetchPage={onPrefetchPage}
				sort={sort}
				onSortChange={onSortChange}
				hideSubflows={hideSubflows}
				onHideSubflowsChange={onHideSubflowsChange}
				flowRunSearch={flowRunSearch}
				onFlowRunSearchChange={onFlowRunSearchChange}
				selectedStates={selectedStates}
				selectedStateTypes={selectedStateTypes}
				onStateTypesChange={onStateTypesChange}
				onStateFilterChange={onStateFilterChange}
				selectedFlows={selectedFlows}
				onFlowFilterChange={onFlowFilterChange}
				selectedDeployments={selectedDeployments}
				onDeploymentFilterChange={onDeploymentFilterChange}
				selectedTags={selectedTags}
				onTagsFilterChange={onTagsFilterChange}
				selectedWorkPools={selectedWorkPools}
				onWorkPoolFilterChange={onWorkPoolFilterChange}
				dateRange={dateRange}
				onDateRangeChange={onDateRangeChange}
				// Scatter plot props
				flowRunHistory={flowRunHistory ?? []}
				scatterPlotDateRange={scatterPlotDateRange}
				// Task runs props
				taskRuns={taskRuns}
				taskRunsPages={taskRunsPage?.pages ?? 0}
				taskRunsPagination={taskRunsPagination}
				onTaskRunsPaginationChange={onTaskRunsPaginationChange}
				onTaskRunsPrefetchPage={onTaskRunsPrefetchPage}
				taskRunsSort={taskRunsSort}
				onTaskRunsSortChange={onTaskRunsSortChange}
				taskRunSearch={taskRunSearch}
				onTaskRunSearchChange={onTaskRunSearchChange}
				onClearFlowRunFilters={onClearFlowRunFilters}
				onClearTaskRunFilters={onClearTaskRunFilters}
				// Saved filters props
				currentFilter={currentFilter}
				savedFilters={savedFiltersForMenu}
				onSelectFilter={onSelectFilter}
				onSaveFilter={onSaveFilter}
				onDeleteFilter={onDeleteFilter}
				onSetDefault={onSetDefault}
				onRemoveDefault={onRemoveDefault}
				isSaveDialogOpen={isSaveDialogOpen}
				onCloseSaveDialog={closeSaveDialog}
				onConfirmSave={confirmSave}
			/>
		);
	},
	loaderDeps: ({ search }) => {
		// The loader fetches both tabs, so switching tabs needn't rerun it.
		const { tab, ...rest } = search;
		void tab;
		return rest;
	},
	beforeLoad: ({ search, cause, location }) => {
		if (cause === "stay") return;
		// `search` still holds V1 params because the router keeps unknown keys.
		const legacy = convertLegacyRunsSearch(search);
		if (legacy) {
			redirect({
				to: "/runs",
				search: { ...searchParams.parse(search), ...legacy },
				hash: location.hash,
				replace: true,
				throw: true,
			});
		}
		const defaults = defaultFilterSearch(search);
		if (defaults) {
			redirect({
				to: "/runs",
				search: { ...search, ...defaults },
				hash: location.hash,
				replace: true,
				throw: true,
			});
		}
	},
	loader: ({ deps, context }) => {
		// Prefetch all queries without blocking the loader
		// This allows the component to render immediately and use placeholderData
		void context.queryClient.prefetchQuery(buildCountFlowRunsQuery());
		void context.queryClient.prefetchQuery(buildCountTaskRunsQuery());
		void context.queryClient.prefetchQuery(buildFlowRunsQuery(deps));
		void context.queryClient.prefetchQuery(buildTaskRunsQuery(deps));
		void context.queryClient.prefetchQuery(buildHistoryQuery(deps));

		// Background async chain: prefetch task run counts for each flow run
		// This prevents suspense when FlowRunCard renders
		void (async () => {
			const pageData = await context.queryClient.ensureQueryData(
				buildFlowRunsQuery(deps),
			);
			const flowRunIds = pageData?.results?.map((run) => run.id) ?? [];
			if (flowRunIds.length > 0) {
				void context.queryClient.prefetchQuery(
					buildGetFlowRunsTaskRunsCountQuery(flowRunIds),
				);
			}
		})().catch(() => {
			// The page shows the flow runs query's error.
		});
	},
	errorComponent: function RunsErrorComponent({
		error,
		reset,
	}: ErrorComponentProps) {
		const serverError = categorizeError(error, "Failed to load runs");
		if (
			serverError.type !== "server-error" &&
			serverError.type !== "client-error"
		) {
			throw error;
		}
		return (
			<div className="flex flex-col gap-4">
				<div>
					<h1 className="text-2xl font-semibold">Runs</h1>
				</div>
				<RouteErrorState error={serverError} onRetry={reset} />
			</div>
		);
	},
	wrapInSuspense: true,
	pendingComponent: PrefectLoading,
});

const usePagination = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const pagination: PaginationState = useMemo(
		() => ({
			page: search.page ?? 1,
			limit: search.limit ?? 100,
		}),
		[search.page, search.limit],
	);

	const onPaginationChange = useCallback(
		(newPagination: PaginationState) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					page: newPagination.page,
					limit: newPagination.limit,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [pagination, onPaginationChange] as const;
};

const useSort = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onSortChange = useCallback(
		(sort: SortFilters) => {
			void navigate({
				to: ".",
				search: (prev) => ({ ...prev, sort, page: 1 }),
				replace: true,
			});
		},
		[navigate],
	);

	return [search.sort, onSortChange] as const;
};

const useHideSubflows = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onHideSubflowsChange = useCallback(
		(hideSubflows: boolean) => {
			void navigate({
				to: ".",
				search: (prev) => ({ ...prev, "hide-subflows": hideSubflows, page: 1 }),
				replace: true,
			});
		},
		[navigate],
	);

	return [search["hide-subflows"], onHideSubflowsChange] as const;
};

const useTab = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onTabChange = useCallback(
		(tab: string) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					tab: tab as "flow-runs" | "task-runs",
					page: 1,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [search.tab, onTabChange] as const;
};

const useFlowRunSearch = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onFlowRunSearchChange = useCallback(
		(flowRunSearch: string) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					"flow-run-search": flowRunSearch,
					page: 1, // Reset pagination when search changes
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [search["flow-run-search"], onFlowRunSearchChange] as const;
};

// Task runs hooks
const useTaskRunsPagination = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const pagination: PaginationState = useMemo(
		() => ({
			page: search["task-runs-page"] ?? 1,
			limit: search["task-runs-limit"] ?? 100,
		}),
		[search["task-runs-page"], search["task-runs-limit"]],
	);

	const onPaginationChange = useCallback(
		(newPagination: PaginationState) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					"task-runs-page": newPagination.page,
					"task-runs-limit": newPagination.limit,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [pagination, onPaginationChange] as const;
};

const useTaskRunsSort = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onSortChange = useCallback(
		(sort: TaskRunSortFilters) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					"task-runs-sort": sort,
					"task-runs-page": 1,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [search["task-runs-sort"], onSortChange] as const;
};

const useTaskRunSearch = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onTaskRunSearchChange = useCallback(
		(taskRunSearch: string) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					"task-run-search": taskRunSearch,
					"task-runs-page": 1, // Reset pagination when search changes
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [search["task-run-search"], onTaskRunSearchChange] as const;
};
