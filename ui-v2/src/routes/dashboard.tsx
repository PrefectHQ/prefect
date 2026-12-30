import { useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute, redirect } from "@tanstack/react-router";
import { Suspense, useCallback, useMemo } from "react";
import { z } from "zod";
import { buildGetSettingsQuery } from "@/api/admin";
import { buildFilterDeploymentsQuery } from "@/api/deployments";
import {
	buildAverageLatenessFlowRunsQuery,
	buildCountFlowRunsQuery,
	buildFilterFlowRunsQuery,
	type FlowRunsCountFilter,
	type FlowRunsFilter,
	toFlowRunsCountFilter,
} from "@/api/flow-runs";
import { buildListFlowsQuery } from "@/api/flows";
import {
	buildCountTaskRunsQuery,
	buildGetFlowRunsTaskRunsCountQuery,
	buildTaskRunsHistoryQuery,
	type TaskRunsCountFilter,
} from "@/api/task-runs";
import { buildListWorkPoolQueuesQuery } from "@/api/work-pool-queues";
import {
	buildFilterWorkPoolsQuery,
	buildListWorkPoolWorkersQuery,
} from "@/api/work-pools";
import {
	buildTaskRunsHistoryFilterFromDashboard,
	DashboardFlowRunsEmptyState,
	DashboardMarketingBanner,
	DashboardWorkPoolsCard,
	FlowRunsCard,
	TaskRunsCard,
} from "@/components/dashboard";
import { FlowRunTagsSelect } from "@/components/flow-runs/flow-run-tags-select";
import {
	Breadcrumb,
	BreadcrumbItem,
	BreadcrumbList,
} from "@/components/ui/breadcrumb";
import { Button } from "@/components/ui/button";
import {
	type DateRangeSelectValue,
	RichDateRangeSelector,
} from "@/components/ui/date-range-select";
import { FlowRunActivityBarGraphTooltipProvider } from "@/components/ui/flow-run-activity-bar-graph";
import { Label } from "@/components/ui/label";
import {
	LayoutWell,
	LayoutWellContent,
	LayoutWellHeader,
} from "@/components/ui/layout-well";
import { PrefectLoading } from "@/components/ui/loading";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { usePageTitle } from "@/hooks/use-page-title";
import { convertLegacyDashboardSearch } from "./-legacy-search";

function FlowRunsCardSkeleton() {
	return (
		<div className="rounded-lg border bg-card text-card-foreground shadow-sm">
			<div className="flex flex-row items-center justify-between p-6 pb-2">
				<Skeleton className="h-6 w-24" />
				<Skeleton className="h-4 w-16" />
			</div>
			<div className="p-6 pt-0 space-y-2">
				<Skeleton className="h-24 w-full" />
				<div className="flex justify-between w-full gap-2">
					{[1, 2, 3, 4, 5].map((i) => (
						<Skeleton key={i} className="h-10 flex-1" />
					))}
				</div>
				<Skeleton className="h-32 w-full" />
			</div>
		</div>
	);
}

function TaskRunsCardSkeleton() {
	return (
		<div className="rounded-lg border bg-card text-card-foreground shadow-sm">
			<div className="flex flex-row items-center justify-between p-6 pb-2">
				<Skeleton className="h-6 w-24" />
			</div>
			<div className="p-6 pt-0 space-y-4">
				<div className="grid gap-1">
					<Skeleton className="h-5 w-20" />
					<Skeleton className="h-4 w-32" />
					<Skeleton className="h-4 w-28" />
				</div>
				<Skeleton className="h-16 w-full" />
			</div>
		</div>
	);
}

function WorkPoolsCardSkeleton() {
	return (
		<div className="rounded-lg border bg-card text-card-foreground shadow-sm">
			<div className="p-6">
				<Skeleton className="h-6 w-32 mb-4" />
			</div>
			<div className="p-6 pt-0 space-y-4">
				<div className="rounded-xl border p-3 space-y-3">
					<div className="flex items-center gap-2">
						<Skeleton className="h-5 w-32" />
						<Skeleton className="h-5 w-5 rounded-full" />
					</div>
					<div className="grid grid-cols-4 gap-2">
						{[1, 2, 3, 4].map((i) => (
							<div key={i} className="space-y-1">
								<Skeleton className="h-3 w-16" />
								<Skeleton className="h-4 w-12" />
							</div>
						))}
					</div>
				</div>
			</div>
		</div>
	);
}

// Valid tab values for flow run state filtering
const FLOW_RUN_STATE_TABS = [
	"FAILED-CRASHED",
	"RUNNING-PENDING-CANCELLING",
	"COMPLETED",
	"SCHEDULED-PAUSED",
	"CANCELLED",
] as const;

type FlowRunStateTab = (typeof FLOW_RUN_STATE_TABS)[number];

// Search params for dashboard filters (flat structure)
const searchParams = z.object({
	hideSubflows: z.boolean().optional().catch(false),
	// V1 links repeat the key for each tag, so one tag parses as a scalar and
	// numeric tags parse as numbers.
	tags: z
		.union([z.string(), z.number(), z.array(z.union([z.string(), z.number()]))])
		.transform((tags) => [tags].flat().map(String))
		.optional()
		.catch(undefined),
	// Flow run state tab selection (defaults to FAILED-CRASHED)
	tab: z.enum(FLOW_RUN_STATE_TABS).optional().catch(undefined),
	// Derived normalized range for downstream queries
	from: z.string().datetime().optional().catch(undefined),
	to: z.string().datetime().optional().catch(undefined),
	// Rich selector flat params - default to span of last 24 hours
	rangeType: z
		.enum(["span", "range", "around", "period"])
		.optional()
		.catch(undefined),
	seconds: z.number().optional().default(-86400).catch(-86400), // default 24h
	start: z.string().datetime().optional(), // for range
	end: z.string().datetime().optional(),
	aroundDate: z.string().datetime().optional(), // for around
	aroundQuantity: z.number().optional(),
	aroundUnit: z.enum(["second", "minute", "hour", "day"]).optional(),
	period: z.enum(["Today"]).optional(),
	// Current page for the flow-runs accordion pagination. Scoped to the
	// flow identified by `flow` so pagination does not bleed across different
	// flow-run state tabs or other flows' accordion sections.
	page: z.number().int().positive().optional().catch(undefined),
	// Flow ID whose accordion page is currently persisted in the URL.
	flow: z.string().optional().catch(undefined),
});

type DashboardSearch = z.infer<typeof searchParams>;

/**
 * Rounds a date to the nearest minute to stabilize query keys.
 * This prevents cache busting from millisecond differences between renders.
 */
function roundToMinute(date: Date): Date {
	const rounded = new Date(date);
	rounded.setSeconds(0, 0);
	return rounded;
}

export function getDateRangeFromSearch(search: DashboardSearch): {
	from: string;
	to: string;
} {
	// Legacy absolute URLs have from/to without a range type.
	if (!search.rangeType && search.from && search.to) {
		return { from: search.from, to: search.to };
	}

	switch (search.rangeType ?? "span") {
		case "span": {
			const now = roundToMinute(new Date());
			const seconds = search.seconds ?? -86400;
			const then = new Date(now.getTime() + seconds * 1000);
			const [a, b] = [now, then].sort((x, y) => x.getTime() - y.getTime());
			return { from: a.toISOString(), to: b.toISOString() };
		}
		case "range": {
			if (search.start && search.end) {
				return { from: search.start, to: search.end };
			}
			break;
		}
		case "around": {
			if (search.aroundDate && search.aroundQuantity && search.aroundUnit) {
				const center = new Date(search.aroundDate);
				const multiplier = {
					second: 1,
					minute: 60,
					hour: 3600,
					day: 86400,
				}[search.aroundUnit];
				const spanSeconds = search.aroundQuantity * multiplier;
				const from = new Date(center.getTime() - spanSeconds * 1000);
				const to = new Date(center.getTime() + spanSeconds * 1000);
				return { from: from.toISOString(), to: to.toISOString() };
			}
			break;
		}
		case "period": {
			const now = roundToMinute(new Date());
			const start = new Date(now);
			start.setHours(0, 0, 0, 0);
			const end = new Date(now);
			end.setHours(23, 59, 59, 999);
			return { from: start.toISOString(), to: end.toISOString() };
		}
	}

	if (search.from && search.to) {
		return { from: search.from, to: search.to };
	}

	const now = roundToMinute(new Date());
	const then = new Date(now.getTime() - 86400 * 1000);
	return { from: then.toISOString(), to: now.toISOString() };
}

function buildFlowRunsFilterFromSearch(
	search: DashboardSearch,
): FlowRunsFilter {
	const { from, to } = getDateRangeFromSearch(search);
	const { tags, hideSubflows } = search;

	const baseFilter: FlowRunsFilter = {
		sort: "EXPECTED_START_TIME_DESC",
		offset: 0,
	};

	const flowRunsFilterObj: NonNullable<FlowRunsFilter["flow_runs"]> = {
		operator: "and_",
	};

	flowRunsFilterObj.expected_start_time = {
		after_: from,
		before_: to,
	};

	if (tags && tags.length > 0) {
		flowRunsFilterObj.tags = {
			operator: "and_",
			all_: tags,
		};
	}

	if (hideSubflows) {
		flowRunsFilterObj.parent_task_run_id = {
			operator: "and_",
			is_null_: true,
		};
	}

	baseFilter.flow_runs = flowRunsFilterObj;

	return baseFilter;
}

/**
 * Builds task run count filters for prefetching in the loader.
 * This matches the filter logic in TaskRunsCard component.
 */
function buildTaskRunsCountFiltersFromSearch(search: DashboardSearch): {
	total: TaskRunsCountFilter;
	completed: TaskRunsCountFilter;
	failed: TaskRunsCountFilter;
	running: TaskRunsCountFilter;
} {
	const { from, to } = getDateRangeFromSearch(search);
	const { tags, hideSubflows } = search;

	// Build base task_runs filter (matches TaskRunsCard's buildBaseCountFilter)
	const taskRunsFilter: NonNullable<TaskRunsCountFilter["task_runs"]> = {
		operator: "and_",
		// Exclude subflow task runs by default (matches Vue's getBaseFilter)
		subflow_runs: {
			exists_: false,
		},
		start_time: {
			after_: from,
			before_: to,
		},
	};

	// Build flow_runs filter for tags and hideSubflows (matching Vue's dashboard mapping)
	let flowRunsFilter: NonNullable<TaskRunsCountFilter["flow_runs"]> | undefined;
	if ((tags && tags.length > 0) || hideSubflows) {
		flowRunsFilter = {
			operator: "and_",
		};

		// Tags filter on flow_runs (matching Vue's flowRuns.tags.anyName)
		if (tags && tags.length > 0) {
			flowRunsFilter.tags = {
				operator: "and_",
				any_: tags,
			};
		}

		// Hide subflows filter (matching Vue's flowRuns.parentTaskRunIdNull)
		if (hideSubflows) {
			flowRunsFilter.parent_task_run_id = {
				operator: "and_",
				is_null_: true,
			};
		}
	}

	const baseFilter: TaskRunsCountFilter = {
		task_runs: taskRunsFilter,
		...(flowRunsFilter && { flow_runs: flowRunsFilter }),
	};

	// Build filters for each state type (matching Vue's CumulativeTaskRunsCard)
	return {
		total: {
			...baseFilter,
			task_runs: {
				...taskRunsFilter,
				state: {
					operator: "and_",
					type: { any_: ["COMPLETED", "FAILED", "CRASHED", "RUNNING"] },
				},
			},
		},
		completed: {
			...baseFilter,
			task_runs: {
				...taskRunsFilter,
				state: {
					operator: "and_",
					type: { any_: ["COMPLETED"] },
				},
			},
		},
		failed: {
			...baseFilter,
			task_runs: {
				...taskRunsFilter,
				state: {
					operator: "and_",
					type: { any_: ["FAILED", "CRASHED"] },
				},
			},
		},
		running: {
			...baseFilter,
			task_runs: {
				...taskRunsFilter,
				state: {
					operator: "and_",
					type: { any_: ["RUNNING"] },
				},
			},
		},
	};
}

/**
 * Filter that requests a single flow run to find if the workspace has any
 * flow runs. An unfiltered count scans the whole flow run table and can
 * exceed the API statement timeout on large tables.
 */
const ANY_FLOW_RUNS_FILTER: FlowRunsFilter = {
	sort: "ID_DESC",
	offset: 0,
	limit: 1,
};

const STATE_TYPE_GROUPS = [
	["FAILED", "CRASHED"],
	["RUNNING", "PENDING", "CANCELLING"],
	["COMPLETED"],
	["SCHEDULED", "PAUSED"],
	["CANCELLED"],
] as const;

export const Route = createFileRoute("/dashboard")({
	validateSearch: searchParams,
	component: RouteComponent,
	pendingComponent: PrefectLoading,
	pendingMs: 400,
	pendingMinMs: 400,
	loaderDeps: ({ search }) => {
		// Exclude accordion-pagination and tab params from loader deps so
		// paginating inside a flow-runs accordion section (or switching state
		// tabs) does not re-run the loader and re-suspend the route, which
		// would otherwise collapse every expanded accordion section.
		const { page, flow, tab, ...rest } = search;
		void page;
		void flow;
		void tab;
		return rest;
	},
	beforeLoad: ({ search }) => {
		// `search` still holds V1 params because the router keeps unknown keys.
		const legacy = convertLegacyDashboardSearch(search);
		if (legacy) {
			redirect({
				to: "/dashboard",
				search: { ...searchParams.parse(search), ...legacy },
				replace: true,
				throw: true,
			});
		}
	},
	loader: async ({ deps, context: { queryClient } }) => {
		void queryClient.prefetchQuery(buildGetSettingsQuery());

		// Prefetch a single flow run to determine if dashboard is empty
		const anyFlowRuns = await queryClient.ensureQueryData(
			buildFilterFlowRunsQuery(ANY_FLOW_RUNS_FILTER, 30_000),
		);

		// If there are no flow runs, skip prefetching other data
		if (anyFlowRuns.length === 0) {
			return;
		}

		// Build the base filter from search params (matches what FlowRunsCard uses)
		const baseFilter = buildFlowRunsFilterFromSearch(deps);
		const { from, to } = getDateRangeFromSearch(deps);

		// Fetch flow runs and work pools in parallel - they're independent
		const [allFlowRuns, workPools] = await Promise.all([
			queryClient.ensureQueryData(buildFilterFlowRunsQuery(baseFilter)),
			queryClient.ensureQueryData(buildFilterWorkPoolsQuery({ offset: 0 })),
		]);

		// Prefetch flows and deployments enrichment data (used by FlowRunsCard)
		// Extract unique flow IDs and deployment IDs from flow runs
		const flowIds = [
			...new Set(
				allFlowRuns
					.map((run) => run.flow_id)
					.filter((id): id is string => Boolean(id)),
			),
		];
		const deploymentIds = [
			...new Set(
				allFlowRuns
					.map((run) => run.deployment_id)
					.filter((id): id is string => Boolean(id)),
			),
		];

		if (flowIds.length > 0) {
			void queryClient.prefetchQuery(
				buildListFlowsQuery({
					flows: { operator: "and_", id: { any_: flowIds } },
					offset: 0,
					sort: "CREATED_DESC",
				}),
			);
		}

		if (deploymentIds.length > 0) {
			void queryClient.prefetchQuery(
				buildFilterDeploymentsQuery({
					deployments: { operator: "and_", id: { any_: deploymentIds } },
					offset: 0,
					sort: "CREATED_DESC",
				}),
			);
		}

		// Prefetch task runs history (used by TaskRunsTrends with useSuspenseQuery)
		const taskRunsHistoryFilter = buildTaskRunsHistoryFilterFromDashboard({
			startDate: from,
			endDate: to,
			tags: deps.tags,
			hideSubflows: deps.hideSubflows,
		});
		void queryClient.prefetchQuery(
			buildTaskRunsHistoryQuery(taskRunsHistoryFilter, 30_000),
		);

		// Convert to count filter (without sort/limit/offset) for count queries
		const countFilter = toFlowRunsCountFilter(baseFilter);

		// Prefetch total count using the count API (used by FlowRunsCard for total display)
		void queryClient.prefetchQuery(
			buildCountFlowRunsQuery(countFilter, 30_000),
		);

		// Prefetch counts for each state type group (used by FlowRunStateTabs)
		STATE_TYPE_GROUPS.forEach((stateTypes) => {
			void queryClient.prefetchQuery(
				buildCountFlowRunsQuery(
					{
						...countFilter,
						flow_runs: {
							...countFilter.flow_runs,
							operator: countFilter.flow_runs?.operator ?? "and_",
							state: { operator: "and_", type: { any_: [...stateTypes] } },
						},
					},
					30_000,
				),
			);
		});

		// Only prefetch the default state type group (Failed/Crashed) to minimize initial load
		// Other tabs will load on-demand when user clicks them
		const defaultStateGroup = STATE_TYPE_GROUPS[0]; // ["FAILED", "CRASHED"]
		const filterWithState: FlowRunsFilter = {
			...baseFilter,
			flow_runs: {
				...baseFilter.flow_runs,
				operator: "and_",
				state: {
					operator: "and_",
					type: {
						any_: [...defaultStateGroup],
					},
				},
			},
		};
		void queryClient
			.fetchQuery(buildFilterFlowRunsQuery(filterWithState, 30_000))
			.then((flowRuns) => {
				if (!flowRuns || flowRuns.length === 0) return;
				// Prefetch task run counts for the first 3 flow runs (matches ITEMS_PER_PAGE in accordion)
				// Each flow run needs its own prefetch to match the query key used by FlowRunTaskRuns component
				const flowRunIds = flowRuns
					.slice(0, 3)
					.map((run) => run.id)
					.filter(Boolean);
				flowRunIds.forEach((flowRunId) => {
					void queryClient.prefetchQuery(
						buildGetFlowRunsTaskRunsCountQuery([flowRunId]),
					);
				});

				// Prefetch flows for accordion (used by FlowRunsAccordion)
				const accordionFlowIds = [
					...new Set(
						flowRuns
							.map((run) => run.flow_id)
							.filter((id): id is string => Boolean(id)),
					),
				];
				if (accordionFlowIds.length > 0) {
					void queryClient.prefetchQuery(
						buildListFlowsQuery({
							flows: { operator: "and_", id: { any_: accordionFlowIds } },
							offset: 0,
							sort: "UPDATED_DESC",
						}),
					);

					// Prefetch per-flow count and last run queries (used by FlowRunsAccordionHeader)
					// This matches the exact filter construction in FlowRunsAccordionHeader component
					accordionFlowIds.forEach((flowId) => {
						// Build filter for this specific flow (matches FlowRunsAccordionHeader.flowFilter)
						const flowFilter: FlowRunsFilter = {
							...filterWithState,
							flows: {
								...(filterWithState.flows ?? {}),
								operator: "and_",
								id: { any_: [flowId] },
							},
						};

						// Prefetch count of flow runs for this flow
						void queryClient.prefetchQuery(
							buildCountFlowRunsQuery(flowFilter, 30_000),
						);

						// Prefetch last flow run for this flow (matches FlowRunsAccordionHeader.lastFlowRunFilter)
						const lastFlowRunFilter: FlowRunsFilter = {
							...flowFilter,
							sort: "EXPECTED_START_TIME_DESC",
							limit: 1,
							offset: 0,
						};
						void queryClient.prefetchQuery(
							buildFilterFlowRunsQuery(lastFlowRunFilter, 30_000),
						);
					});
				}
			})
			.catch(() => {
				// Swallow errors so a failed prefetch doesn't break the loader
			});

		// Prefetch task run count queries (used by TaskRunsCard)
		// This matches the 4 count queries made by TaskRunsCard component
		const taskRunsCountFilters = buildTaskRunsCountFiltersFromSearch(deps);
		void queryClient.prefetchQuery(
			buildCountTaskRunsQuery(taskRunsCountFilters.total, 30_000),
		);
		void queryClient.prefetchQuery(
			buildCountTaskRunsQuery(taskRunsCountFilters.completed, 30_000),
		);
		void queryClient.prefetchQuery(
			buildCountTaskRunsQuery(taskRunsCountFilters.failed, 30_000),
		);
		void queryClient.prefetchQuery(
			buildCountTaskRunsQuery(taskRunsCountFilters.running, 30_000),
		);

		// Prefetch nested queries for each active work pool to minimize loading states
		const activeWorkPools = workPools.filter((pool) => !pool.is_paused);
		activeWorkPools.forEach((workPool) => {
			// Prefetch workers and queues (existing)
			void queryClient.prefetchQuery(
				buildListWorkPoolWorkersQuery(workPool.name),
			);
			void queryClient.prefetchQuery(
				buildListWorkPoolQueuesQuery(workPool.name),
			);

			// Build base flow_runs filter object (matches DashboardWorkPoolCard)
			const workPoolFlowRunsObj: NonNullable<FlowRunsFilter["flow_runs"]> = {
				operator: "and_",
				expected_start_time: {
					after_: from,
					before_: to,
				},
			};

			if (deps.tags && deps.tags.length > 0) {
				workPoolFlowRunsObj.tags = {
					operator: "and_",
					all_: deps.tags,
				};
			}

			if (deps.hideSubflows) {
				workPoolFlowRunsObj.parent_task_run_id = {
					operator: "and_",
					is_null_: true,
				};
			}

			const workPoolFlowRunsFilter: FlowRunsFilter = {
				sort: "ID_DESC",
				offset: 0,
				work_pools: {
					operator: "and_",
					id: { any_: [workPool.id] },
				},
				flow_runs: workPoolFlowRunsObj,
			};

			// Prefetch mini bar chart flow runs (used by WorkPoolMiniBarChart)
			const miniBarChartFilter: FlowRunsFilter = {
				limit: 24,
				sort: "EXPECTED_START_TIME_DESC",
				offset: 0,
				work_pools: {
					operator: "and_",
					id: { any_: [workPool.id] },
				},
				flow_runs: workPoolFlowRunsObj,
			};
			void queryClient.prefetchQuery(
				buildFilterFlowRunsQuery(miniBarChartFilter, 30_000),
			);

			// Prefetch completeness stats (used by WorkPoolFlowRunCompleteness)
			// All runs filter (completed, failed, crashed)
			const allRunsFilter: FlowRunsCountFilter = {
				...workPoolFlowRunsFilter,
				work_pools: {
					operator: "and_",
					id: { any_: [workPool.id] },
				},
				flow_runs: {
					...workPoolFlowRunsObj,
					state: {
						operator: "and_",
						type: {
							any_: ["COMPLETED", "FAILED", "CRASHED"],
						},
					},
				},
			};
			void queryClient.prefetchQuery(
				buildCountFlowRunsQuery(allRunsFilter, 30_000),
			);

			// Completed runs filter
			const completedRunsFilter: FlowRunsCountFilter = {
				...workPoolFlowRunsFilter,
				work_pools: {
					operator: "and_",
					id: { any_: [workPool.id] },
				},
				flow_runs: {
					...workPoolFlowRunsObj,
					state: {
						operator: "and_",
						type: {
							any_: ["COMPLETED"],
						},
					},
				},
			};
			void queryClient.prefetchQuery(
				buildCountFlowRunsQuery(completedRunsFilter, 30_000),
			);

			// Prefetch late count (used by DashboardWorkPoolLateCount)
			const lateFlowRunsFilter: FlowRunsCountFilter = {
				...workPoolFlowRunsFilter,
				work_pools: {
					operator: "and_",
					name: { any_: [workPool.name] },
				},
				flow_runs: {
					...workPoolFlowRunsObj,
					state: {
						operator: "and_",
						name: {
							any_: ["Late"],
						},
					},
				},
			};
			void queryClient.prefetchQuery(
				buildCountFlowRunsQuery(lateFlowRunsFilter, 30_000),
			);

			// Prefetch average lateness (used by WorkPoolAverageLateTime)
			const latenessFilter: FlowRunsFilter = {
				sort: "ID_DESC",
				offset: 0,
				work_pools: {
					operator: "and_",
					id: { any_: [workPool.id] },
				},
				flow_runs: workPoolFlowRunsObj,
			};
			void queryClient.prefetchQuery(
				buildAverageLatenessFlowRunsQuery(latenessFilter, 30_000),
			);

			// Prefetch total count (used by DashboardWorkPoolFlowRunsTotal)
			const totalCountFilter: FlowRunsCountFilter = {
				...workPoolFlowRunsFilter,
				work_pools: {
					operator: "and_",
					name: { any_: [workPool.name] },
				},
				flow_runs: {
					...workPoolFlowRunsObj,
					state: {
						operator: "and_",
						type: {
							any_: ["COMPLETED", "FAILED", "CRASHED"],
						},
					},
				},
			};
			void queryClient.prefetchQuery(
				buildCountFlowRunsQuery(totalCountFilter, 30_000),
			);
		});
	},
	wrapInSuspense: true,
});

function omitKeys<T extends object, K extends readonly (keyof T)[]>(
	obj: T,
	keys: K,
): Omit<T, K[number]> {
	const clone: Record<string, unknown> = {
		...(obj as Record<string, unknown>),
	};
	for (const k of keys as readonly string[]) {
		delete clone[k];
	}
	return clone as Omit<T, K[number]>;
}

export function RouteComponent() {
	usePageTitle("Dashboard");
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	// Check if there are any flow runs at all (unfiltered, one run only)
	const { data: anyFlowRuns } = useSuspenseQuery(
		buildFilterFlowRunsQuery(ANY_FLOW_RUNS_FILTER, 30_000),
	);
	const isEmpty = anyFlowRuns.length === 0;

	// Derive UI states with sensible defaults
	const hideSubflows = search.hideSubflows ?? false;
	const tags = search.tags ?? [];
	const dateRangeValue = useMemo<DateRangeSelectValue>(() => {
		if (!search.rangeType && search.from && search.to) {
			return {
				type: "range",
				startDate: new Date(search.from),
				endDate: new Date(search.to),
			};
		}

		switch (search.rangeType ?? "span") {
			case "span": {
				const seconds = search.seconds ?? -86400; // default 24h
				return { type: "span", seconds };
			}
			case "range": {
				if (search.start && search.end) {
					return {
						type: "range",
						startDate: new Date(search.start),
						endDate: new Date(search.end),
					};
				}
				return { type: "span", seconds: -86400 };
			}
			case "around": {
				if (search.aroundDate && search.aroundQuantity && search.aroundUnit) {
					return {
						type: "around",
						date: new Date(search.aroundDate),
						quantity: search.aroundQuantity,
						unit: search.aroundUnit,
					};
				}
				return { type: "span", seconds: -86400 };
			}
			case "period": {
				return { type: "period", period: search.period ?? "Today" };
			}
			default:
				return { type: "span", seconds: -86400 };
		}
	}, [
		search.rangeType,
		search.from,
		search.to,
		search.seconds,
		search.start,
		search.end,
		search.aroundDate,
		search.aroundQuantity,
		search.aroundUnit,
		search.period,
	]);

	const onToggleHideSubflows = useCallback(
		(checked: boolean) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					hideSubflows: checked,
					// Changing the filter can change which flows show up, so reset
					// the persisted accordion pagination to avoid bleed-over.
					flow: undefined,
					page: undefined,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	const onTagsChange = useCallback(
		(nextTags: string[]) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					tags: nextTags.length ? nextTags : undefined,
					flow: undefined,
					page: undefined,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	// Convert tab string to state types array and vice versa
	const selectedStates = useMemo(() => {
		const tab = search.tab ?? "FAILED-CRASHED";
		return tab.split("-") as Array<
			| "FAILED"
			| "CRASHED"
			| "RUNNING"
			| "PENDING"
			| "CANCELLING"
			| "COMPLETED"
			| "SCHEDULED"
			| "PAUSED"
			| "CANCELLED"
		>;
	}, [search.tab]);

	const onTabChange = useCallback(
		(
			states: Array<
				| "FAILED"
				| "CRASHED"
				| "RUNNING"
				| "PENDING"
				| "CANCELLING"
				| "COMPLETED"
				| "SCHEDULED"
				| "PAUSED"
				| "CANCELLED"
			>,
		) => {
			const tabValue = states.join("-") as FlowRunStateTab;
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					// Only set tab if it's not the default (FAILED-CRASHED)
					tab: tabValue === "FAILED-CRASHED" ? undefined : tabValue,
					// Reset accordion pagination when switching state tabs,
					// since the set of flows shown changes per tab.
					flow: undefined,
					page: undefined,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	const onAccordionPageChange = useCallback(
		(flowId: string, nextPage: number) => {
			void navigate({
				to: ".",
				search: (prev) => {
					// Drop pagination params when returning to the first page to keep
					// URLs clean. Otherwise, also pin the current state tab so shared
					// links restore the accordion's state (tab + flow + page) exactly.
					if (nextPage === 1) {
						return { ...prev, flow: undefined, page: undefined };
					}
					return {
						...prev,
						tab: prev.tab ?? "FAILED-CRASHED",
						flow: flowId,
						page: nextPage,
					};
				},
				replace: true,
			});
		},
		[navigate],
	);

	const onDateRangeChange = useCallback(
		(next: DateRangeSelectValue) => {
			void navigate({
				to: ".",
				search: (prev: DashboardSearch) => {
					// Changing the date range changes which flow runs appear in
					// the accordion, so reset the persisted accordion pagination
					// to avoid bleed-over (mirrors other filter handlers).
					if (!next) {
						return omitKeys(prev, [
							"rangeType",
							"seconds",
							"start",
							"end",
							"aroundDate",
							"aroundQuantity",
							"aroundUnit",
							"period",
							"from",
							"to",
							"flow",
							"page",
						] as const);
					}

					// Compute normalized from/to for convenience
					let fromIso: string | undefined;
					let toIso: string | undefined;
					switch (next.type) {
						case "span": {
							return {
								...prev,
								rangeType: "span",
								seconds: next.seconds,
								from: undefined,
								to: undefined,
								flow: undefined,
								page: undefined,
							};
						}
						case "range": {
							fromIso = next.startDate.toISOString();
							toIso = next.endDate.toISOString();
							return {
								...prev,
								rangeType: "range",
								start: fromIso,
								end: toIso,
								from: fromIso,
								to: toIso,
								flow: undefined,
								page: undefined,
							};
						}
						case "around": {
							const center = next.date;
							const multiplier = {
								second: 1,
								minute: 60,
								hour: 3600,
								day: 86400,
							}[next.unit];
							const spanSeconds = next.quantity * multiplier;
							const from = new Date(center.getTime() - spanSeconds * 1000);
							const to = new Date(center.getTime() + spanSeconds * 1000);
							fromIso = from.toISOString();
							toIso = to.toISOString();
							return {
								...prev,
								rangeType: "around",
								aroundDate: center.toISOString(),
								aroundQuantity: next.quantity,
								aroundUnit: next.unit,
								from: fromIso,
								to: toIso,
								flow: undefined,
								page: undefined,
							};
						}
						case "period": {
							// Only Today supported; is relative so revisiting the URL
							// on a later day resolves to that day
							return {
								...prev,
								rangeType: "period",
								period: next.period,
								from: undefined,
								to: undefined,
								flow: undefined,
								page: undefined,
							};
						}
					}
				},
				replace: true,
			});
		},
		[navigate],
	);

	// Compute the date range from search params (defaults are set in zod schema)
	const { from, to } = getDateRangeFromSearch(search);

	return (
		<FlowRunActivityBarGraphTooltipProvider>
			<LayoutWell>
				<LayoutWellContent>
					<LayoutWellHeader className="pb-4 md:pb-6">
						<div className="flex flex-col space-y-4 md:space-y-0 md:flex-row md:items-center md:justify-between">
							<div>
								<Breadcrumb>
									<BreadcrumbList>
										<BreadcrumbItem className="text-xl font-semibold">
											Dashboard
										</BreadcrumbItem>
									</BreadcrumbList>
								</Breadcrumb>
							</div>
							{!isEmpty && (
								<div className="flex flex-col w-full max-w-full gap-2 md:w-auto md:inline-flex md:flex-row items-center">
									{/* Filters */}
									<div className="flex items-center gap-2 w-full md:w-auto">
										<div className="pr-2 w-full md:w-auto flex items-center gap-2">
											<Switch
												id="hide-subflows"
												checked={hideSubflows}
												onCheckedChange={onToggleHideSubflows}
											/>
											<Label htmlFor="hide-subflows">Hide subflows</Label>
										</div>
										<div className="min-w-0 w-60">
											<FlowRunTagsSelect
												value={tags}
												onChange={onTagsChange}
												placeholder="All tags"
											/>
										</div>
										<div className="min-w-0">
											<RichDateRangeSelector
												value={dateRangeValue}
												onValueChange={onDateRangeChange}
												placeholder="Select a time span"
											/>
										</div>
									</div>
								</div>
							)}
						</div>
					</LayoutWellHeader>

					{isEmpty ? (
						<DashboardFlowRunsEmptyState />
					) : (
						<div className="grid grid-cols-1 gap-4 items-start xl:grid-cols-2 mb-4">
							{/* Main content - Flow Runs Card */}
							<div className="space-y-4">
								<Suspense fallback={<FlowRunsCardSkeleton />}>
									<FlowRunsCard
										filter={{
											startDate: from,
											endDate: to,
											tags: search.tags,
											hideSubflows: search.hideSubflows,
										}}
										selectedStates={selectedStates}
										onStateChange={onTabChange}
										activeAccordionFlowId={search.flow}
										accordionPage={search.page ?? 1}
										onAccordionPageChange={onAccordionPageChange}
									/>
								</Suspense>
							</div>

							{/* Sidebar - Task Runs and Work Pools Cards */}
							<div className="grid grid-cols-1 gap-4">
								<Suspense fallback={<TaskRunsCardSkeleton />}>
									<TaskRunsCard
										filter={{
											startDate: from,
											endDate: to,
											tags: search.tags,
											hideSubflows: search.hideSubflows,
										}}
									/>
								</Suspense>

								<Suspense fallback={<WorkPoolsCardSkeleton />}>
									<DashboardWorkPoolsCard
										filter={{
											startDate: from,
											endDate: to,
											tags: search.tags,
											hideSubflows: search.hideSubflows,
										}}
									/>
								</Suspense>
							</div>
						</div>
					)}

					<DashboardMarketingBanner
						className="mt-8"
						title="Ready to scale?"
						subtitle="Webhooks, role and object-level security, and serverless push work pools on Prefect Cloud"
						actions={
							<a
								href="https://www.prefect.io/cloud-vs-oss?utm_source=oss&utm_medium=oss&utm_campaign=oss&utm_term=none&utm_content=none"
								target="_blank"
								rel="noreferrer"
							>
								<Button>Upgrade to Cloud</Button>
							</a>
						}
					/>
				</LayoutWellContent>
			</LayoutWell>
		</FlowRunActivityBarGraphTooltipProvider>
	);
}
