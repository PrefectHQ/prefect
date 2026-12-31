import {
	keepPreviousData,
	queryOptions,
	useMutation,
	useQueryClient,
} from "@tanstack/react-query";
import type { Deployment } from "@/api/deployments";
import type { Flow } from "@/api/flows";
import type { components } from "@/api/prefect";
import { getQueryService } from "@/api/service";

export type FlowRun = components["schemas"]["FlowRunResponse"];
export type FlowRunWithFlow = FlowRun & {
	flow: Flow;
};
export type FlowRunWithDeploymentAndFlow = FlowRun & {
	deployment: Deployment;
	flow: Flow;
};
export type FlowRunsFilter = components["schemas"]["Body_read_flow_runs"];

export type FlowRunsPaginateFilter =
	components["schemas"]["Body_paginate_flow_runs"];

export type FlowRunsCountFilter = components["schemas"]["Body_count_flow_runs"];

export type FlowRunHistoryFilter =
	components["schemas"]["Body_read_flow_run_history"];

export type SimpleFlowRun = components["schemas"]["SimpleFlowRun"];

export type CreateNewFlowRun = components["schemas"]["DeploymentFlowRunCreate"];

/**
 * Converts a FlowRunsFilter to a FlowRunsCountFilter by extracting only the
 * filter properties that are valid for the count endpoint.
 *
 * The count endpoint does not accept sort, limit, or offset parameters.
 *
 * @param filter - The FlowRunsFilter to convert
 * @returns A FlowRunsCountFilter with only the valid filter properties
 */
export function toFlowRunsCountFilter(
	filter: FlowRunsFilter,
): FlowRunsCountFilter {
	return {
		flows: filter.flows,
		flow_runs: filter.flow_runs,
		task_runs: filter.task_runs,
		deployments: filter.deployments,
		work_pools: filter.work_pools,
		work_pool_queues: filter.work_pool_queues,
	};
}

/**
 * The request body for setting a flow run state
 */
type SetFlowRunStateBody = components["schemas"]["Body_set_flow_run_state"];

/**
 * Parameters for setting a flow run state, combining the path param with the request body
 */
type SetFlowRunStateParams = {
	id: string;
} & SetFlowRunStateBody;

/**
 * Query key factory for flows-related queries
 *
 * @property {function} all - Returns base key for all flow run queries
 * @property {function} lists - Returns key for all list-type flow run queries
 * @property {function} list - Generates key for a specific filtered flow run query
 * @property {function} paginate - Returns key for all paginated flow run queries
 * @property {function} counts - Returns key for all count-type flow run queries
 * @property {function} count - Generates key for a specific count query
 * @property {function} lateness - Returns key for all lateness-type flow run queries
 * @property {function} latenessWithFilter - Generates key for a specific lateness query with filter
 * @property {function} details - Returns key for all details-type flow run queries
 * @property {function} detail - Generates key for a specific details-type flow run query
 *
 * ```
 * all    	=> 	['flowRuns']
 * lists  	=>  ['flowRuns', 'list']
 * filter	=>	['flowRuns', 'list', 'filter', {...filters}]
 * filterRelative	=>	['flowRuns', 'list', 'filter', {...filters}, range]
 * paginate	=>	['flowRuns', 'list', 'paginate', {...filters}]
 * paginateRelative	=>	['flowRuns', 'list', 'paginate', {...filters}, range]
 * counts	=>	['flowRuns', 'count']
 * count	=>	['flowRuns', 'count', {...filters}]
 * lateness	=>	['flowRuns', 'lateness']
 * latenessWithFilter	=>	['flowRuns', 'lateness', {...filters}]
 * history	=>	['flowRuns', 'history']
 * historyWithFilter	=>	['flowRuns', 'history', {...filters}]
 * historyRelative	=>	['flowRuns', 'history', {...filters}, range]
 * details	=>	['flowRuns', 'details']
 * detail	=>	['flowRuns', 'details', id]
 * ```
 */
export const queryKeyFactory = {
	all: () => ["flowRuns"] as const,
	lists: () => [...queryKeyFactory.all(), "list"] as const,
	filter: (filter: FlowRunsFilter) =>
		[...queryKeyFactory.lists(), "filter", filter] as const,
	filterRelative: (filter: FlowRunsFilter, range?: string) =>
		[...queryKeyFactory.lists(), "filter", filter, range] as const,
	paginate: (filter: FlowRunsPaginateFilter) =>
		[...queryKeyFactory.lists(), "paginate", filter] as const,
	paginateRelative: (filter: FlowRunsPaginateFilter, range?: string) =>
		[...queryKeyFactory.lists(), "paginate", filter, range] as const,
	counts: () => [...queryKeyFactory.all(), "count"] as const,
	count: (filter: FlowRunsCountFilter) =>
		[...queryKeyFactory.counts(), filter] as const,
	lateness: () => [...queryKeyFactory.all(), "lateness"] as const,
	latenessWithFilter: (filter: FlowRunsFilter) =>
		[...queryKeyFactory.lateness(), filter] as const,
	history: () => [...queryKeyFactory.all(), "history"] as const,
	historyWithFilter: (filter: FlowRunHistoryFilter) =>
		[...queryKeyFactory.history(), filter] as const,
	historyRelative: (filter: FlowRunHistoryFilter, range?: string) =>
		[...queryKeyFactory.history(), filter, range] as const,
	details: () => [...queryKeyFactory.all(), "details"] as const,
	detail: (id: string) => [...queryKeyFactory.details(), id] as const,
	input: (id: string, key: string) =>
		[...queryKeyFactory.detail(id), "input", key] as const,
};

/**
 * Builds a query configuration for fetching filtered flow runs
 *
 * @param filter - Filter parameters for the flow runs query.
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data, isLoading, error } = useQuery(buildFilterFlowRunsQuery({
 *   offset: 0,
 *   sort: "CREATED_DESC",
 *   flow_runs: {
 *     name: { like_: "my-flow-run" }
 *   }
 * }));
 * ```
 */
export const buildFilterFlowRunsQuery = (
	filter: FlowRunsFilter = {
		sort: "ID_DESC",
		offset: 0,
	},
	refetchInterval = 30_000,
) => {
	return queryOptions({
		queryKey: queryKeyFactory.filter(filter),
		queryFn: () => filterFlowRuns(filter),
		staleTime: 1000,
		refetchInterval,
	});
};

/**
 * Like `buildFilterFlowRunsQuery`, for a relative date range such as
 * "past-7-days". The key holds `range` in place of its dates, which change every
 * second; `getFilter` builds the full filter on each fetch.
 */
export const buildFilterFlowRunsRelativeQuery = (
	filter: FlowRunsFilter,
	range: string | undefined,
	getFilter: () => FlowRunsFilter,
	refetchInterval = 30_000,
) => {
	return queryOptions({
		queryKey: queryKeyFactory.filterRelative(filter, range),
		queryFn: () => filterFlowRuns(getFilter()),
		staleTime: 1000,
		refetchInterval,
	});
};

const filterFlowRuns = async (filter: FlowRunsFilter) => {
	const res = await (await getQueryService()).POST("/flow_runs/filter", {
		body: filter,
	});
	return res.data ?? ([] satisfies FlowRun[]);
};

/**
 * Builds a query configuration for fetching filtered flow runs
 *
 * @param filter - Filter parameters for the flow runs pagination query.
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data } = useSuspenseQuery(buildPaginateFlowRunsQuery());
 * ```
 */
export const buildPaginateFlowRunsQuery = (
	filter: FlowRunsPaginateFilter = {
		page: 1,
		sort: "START_TIME_DESC",
	},
	refetchInterval = 30_000,
) => {
	return queryOptions({
		queryKey: queryKeyFactory.paginate(filter),
		queryFn: () => paginateFlowRuns(filter),
		placeholderData: keepPreviousData,
		staleTime: 1000,
		refetchInterval,
	});
};

/**
 * Like `buildPaginateFlowRunsQuery`, for a relative date range such as
 * "past-7-days". The key holds `range` in place of its dates, which change every
 * second; `getFilter` builds the full filter on each fetch.
 */
export const buildPaginateFlowRunsRelativeQuery = (
	filter: FlowRunsPaginateFilter,
	range: string | undefined,
	getFilter: () => FlowRunsPaginateFilter,
) => {
	return queryOptions({
		queryKey: queryKeyFactory.paginateRelative(filter, range),
		queryFn: () => paginateFlowRuns(getFilter()),
		placeholderData: keepPreviousData,
		staleTime: 1000,
		refetchInterval: 30_000,
	});
};

const paginateFlowRuns = async (filter: FlowRunsPaginateFilter) => {
	const res = await (await getQueryService()).POST("/flow_runs/paginate", {
		body: filter,
	});
	if (!res.data) {
		throw new Error("'data' expected");
	}
	return res.data;
};

/**
 * Builds a query configuration for fetching a flow run by id
 *
 * @param id - The id of the flow run to fetch
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data } = useSuspenseQuery(buildGetFlowRunDetailsQuery("id-0"));
 * ```
 */
export const buildGetFlowRunDetailsQuery = (id: string) => {
	return queryOptions({
		queryKey: queryKeyFactory.detail(id),
		queryFn: async () => {
			const res = await (await getQueryService()).GET("/flow_runs/{id}", {
				params: { path: { id } },
			});

			if (!res.data) {
				throw new Error(
					`Received empty response from server for flow run ${id}`,
				);
			}
			return res.data;
		},
	});
};

/**
 * Builds a query configuration for fetching flow run input by key
 *
 * @param id - The flow run id
 * @param key - The input key (e.g., "schema", "description")
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data: schema } = useQuery(buildGetFlowRunInputQuery(flowRunId, "schema"));
 * ```
 */
export const buildGetFlowRunInputQuery = (id: string, key: string) => {
	return queryOptions({
		queryKey: queryKeyFactory.input(id, key),
		queryFn: async () => {
			const res = await (await getQueryService()).GET(
				"/flow_runs/{id}/input/{key}",
				{
					params: { path: { id, key } },
				},
			);
			return res.data;
		},
	});
};

/**
 * Builds a query configuration for counting flow runs
 *
 * @param filter - Filter parameters for the flow runs count query.
 * @param refetchInterval - Interval for refetching the count (default 60 seconds for late runs)
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data: lateRunsCount } = useSuspenseQuery(buildCountFlowRunsQuery({
 *   flow_runs: {
 *     state: { type: { any_: ["LATE"] } }
 *   }
 * }));
 * ```
 */
export const buildCountFlowRunsQuery = (
	filter: FlowRunsCountFilter = {},
	refetchInterval = 60000, // Check every minute for late runs
) =>
	queryOptions({
		queryKey: queryKeyFactory.count(filter),
		queryFn: async () => {
			const res = await (await getQueryService()).POST("/flow_runs/count", {
				body: filter,
			});
			return res.data ?? 0;
		},
		refetchInterval,
		placeholderData: keepPreviousData,
	});

/**
 * Builds a query configuration for fetching the average lateness of flow runs
 *
 * @param filter - Filter parameters for the flow runs
 * @param refetchInterval - Interval for refetching the average lateness (default 30 seconds)
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data: avgLateness } = useSuspenseQuery(buildAverageLatenessFlowRunsQuery({
 *   flow_runs: {
 *     state: { name: { any_: ["Late"] } }
 *   }
 * }));
 * ```
 */
export const buildAverageLatenessFlowRunsQuery = (
	filter: FlowRunsFilter = {
		sort: "ID_DESC",
		offset: 0,
	},
	refetchInterval = 30_000,
) =>
	queryOptions({
		queryKey: queryKeyFactory.latenessWithFilter(filter),
		queryFn: async (): Promise<number | null> => {
			const res = await (await getQueryService()).POST("/flow_runs/lateness", {
				body: filter,
			});
			return res.data ?? null;
		},
		refetchInterval,
		placeholderData: keepPreviousData,
	});

/**
 * Builds a query configuration for fetching flow run history for scatter plot visualization
 *
 * @param filter - Filter parameters for the flow run history query.
 * @param refetchInterval - Interval for refetching the history (default 30 seconds)
 * @returns Query configuration object for use with TanStack Query
 *
 * @example
 * ```ts
 * const { data: history } = useSuspenseQuery(buildFlowRunHistoryQuery({
 *   sort: "EXPECTED_START_TIME_DESC",
 *   limit: 1000
 * }));
 * ```
 */
export const buildFlowRunHistoryQuery = (
	filter: FlowRunHistoryFilter = {
		sort: "EXPECTED_START_TIME_DESC",
		limit: 1000,
		offset: 0,
	},
	refetchInterval = 30_000,
) =>
	queryOptions({
		queryKey: queryKeyFactory.historyWithFilter(filter),
		queryFn: () => fetchFlowRunHistory(filter),
		placeholderData: keepPreviousData,
		staleTime: 1000,
		refetchInterval,
	});

/**
 * Like `buildFlowRunHistoryQuery`, for a relative date range such as
 * "past-7-days". The key holds `range` in place of its dates, which change every
 * second; `getFilter` builds the full filter on each fetch.
 */
export const buildFlowRunHistoryRelativeQuery = (
	filter: FlowRunHistoryFilter,
	range: string | undefined,
	getFilter: () => FlowRunHistoryFilter,
	refetchInterval = 30_000,
) =>
	queryOptions({
		queryKey: queryKeyFactory.historyRelative(filter, range),
		queryFn: () => fetchFlowRunHistory(getFilter()),
		placeholderData: keepPreviousData,
		staleTime: 1000,
		refetchInterval,
	});

const fetchFlowRunHistory = async (filter: FlowRunHistoryFilter) => {
	const res = await (await getQueryService()).POST("/ui/flow_runs/history", {
		body: filter,
	});
	return res.data ?? ([] satisfies SimpleFlowRun[]);
};

// ----- ✍🏼 Mutations 🗄️
// ----------------------------

/**
 * Hook for deleting a flow run
 *
 * @returns Mutation object for deleting a flow run with loading/error states and trigger function
 *
 * @example
 * ```ts
 * const { deleteFlowRun, isLoading } = useDeleteFlowRun();
 *
 * deleteflowRun(id, {
 *   onSuccess: () => {
 *     // Handle successful deletion
 *     console.log('Flow run deleted successfully');
 *   },
 *    (error) => {
 *     // Handle error
 *     console.error('Failed to delete flow run:', error);
 *   }
 * });
 * ```
 */
export const useDeleteFlowRun = () => {
	const queryClient = useQueryClient();
	const { mutate: deleteFlowRun, ...rest } = useMutation({
		mutationFn: async (id: string) =>
			(await getQueryService()).DELETE("/flow_runs/{id}", {
				params: { path: { id } },
			}),
		onSuccess: () => {
			// After a successful creation, invalidate only list queries to refetch
			return queryClient.invalidateQueries({
				queryKey: queryKeyFactory.lists(),
			});
		},
	});
	return {
		deleteFlowRun,
		...rest,
	};
};

type MutateCreateFlowRun = {
	id: string;
} & CreateNewFlowRun;

export const deploymentCreateFlowRunMutationKey = [
	"flowRuns",
	"create-from-deployment",
] as const;
/**
 * Hook for creating a new flow run from an automation
 *
 * @returns Mutation object for creating a flow run with loading/error states and trigger function
 *
 * @example
 * ```ts
 * const { createDeploymentFlowRun, isLoading } = useDeploymentCreateFlowRun();
 *
 * createDeploymentFlowRun({ deploymentId, ...body }, {
 *   onSuccess: () => {
 *     // Handle successful creation
 *     console.log('Flow run created successfully');
 *   },
 *    (error) => {
 *     // Handle error
 *     console.error('Failed to create flow run:', error);
 *   }
 * });
 * ```
 */
export const useDeploymentCreateFlowRun = () => {
	const queryClient = useQueryClient();
	const { mutate: createDeploymentFlowRun, ...rest } = useMutation({
		mutationKey: deploymentCreateFlowRunMutationKey,
		mutationFn: async ({ id, ...body }: MutateCreateFlowRun) => {
			const res = await (await getQueryService()).POST(
				"/deployments/{id}/create_flow_run",
				{
					body,
					params: { path: { id } },
				},
			);

			if (!res.data) {
				throw new Error("'data' expected");
			}
			return res.data;
		},
		onSuccess: () => {
			// After a successful creation, invalidate only list queries to refetch
			return queryClient.invalidateQueries({
				queryKey: queryKeyFactory.lists(),
			});
		},
	});
	return {
		createDeploymentFlowRun,
		...rest,
	};
};

/**
 * Hook for changing a flow run's state
 *
 * @returns Mutation object for setting a flow run state with loading/error states and trigger function
 *
 * @example
 * ```ts
 * const { setFlowRunState, isLoading } = useSetFlowRunState();
 *
 * setFlowRunState({
 *   id: "flow-run-id",
 *   state: { type: "COMPLETED" },
 *   message: "State changed by user"
 * });
 * ```
 */
export const useSetFlowRunState = () => {
	const queryClient = useQueryClient();
	const { mutate: setFlowRunState, ...rest } = useMutation({
		mutationFn: async ({ id, ...params }: SetFlowRunStateParams) => {
			const res = await (await getQueryService()).POST(
				"/flow_runs/{id}/set_state",
				{
					params: { path: { id } },
					body: params,
				},
			);

			if (!res.data) {
				throw new Error("'data' expected");
			}
			return res.data;
		},
		onMutate: async ({ id, state }) => {
			await queryClient.cancelQueries({ queryKey: queryKeyFactory.detail(id) });

			const previousFlowRun = queryClient.getQueryData<FlowRun>(
				queryKeyFactory.detail(id),
			);

			if (previousFlowRun?.state) {
				queryClient.setQueryData<FlowRun>(queryKeyFactory.detail(id), {
					...previousFlowRun,
					state: {
						id: previousFlowRun.state.id,
						type: state.type,
						name: state.name ?? previousFlowRun.state.name,
						message: state.message ?? previousFlowRun.state.message,
						timestamp: new Date().toISOString(),
						data: previousFlowRun.state.data,
						state_details: previousFlowRun.state.state_details,
					},
				});
			}

			return { previousFlowRun };
		},
		onError: (_err, { id }, context) => {
			// Roll back optimistic update on error
			if (context?.previousFlowRun) {
				queryClient.setQueryData(
					queryKeyFactory.detail(id),
					context.previousFlowRun,
				);
			}
		},
		onSettled: (_data, _error, { id }) => {
			void Promise.all([
				queryClient.invalidateQueries({ queryKey: queryKeyFactory.lists() }),
				queryClient.invalidateQueries({ queryKey: queryKeyFactory.detail(id) }),
			]);
		},
	});
	return {
		setFlowRunState,
		...rest,
	};
};

/**
 * Parameters for resuming a flow run
 */
type ResumeFlowRunParams = {
	id: string;
	runInput?: Record<string, unknown>;
};

/**
 * Hook for resuming a paused flow run
 *
 * @returns Mutation object for resuming a flow run with loading/error states and trigger function
 *
 * @example
 * ```ts
 * const { resumeFlowRun, isPending } = useResumeFlowRun();
 *
 * resumeFlowRun({ id: "flow-run-id" }, {
 *   onSuccess: () => toast.success("Flow run resumed"),
 *   onError: (error) => toast.error(error.message)
 * });
 * ```
 */
export const useResumeFlowRun = () => {
	const queryClient = useQueryClient();
	const {
		mutate: resumeFlowRun,
		mutateAsync: resumeFlowRunAsync,
		...rest
	} = useMutation({
		mutationFn: async ({ id, runInput }: ResumeFlowRunParams) => {
			const res = await (await getQueryService()).POST(
				"/flow_runs/{id}/resume",
				{
					params: { path: { id } },
					body: runInput ? { run_input: runInput } : undefined,
				},
			);

			if (!res.data) {
				throw new Error("'data' expected");
			}

			// Check orchestration result status
			if (res.data.status !== "ACCEPT") {
				const reason =
					res.data.details && "reason" in res.data.details
						? res.data.details.reason
						: "Resume request was not accepted";
				throw new Error(reason ?? "Resume request was not accepted");
			}

			return res.data;
		},
		onSettled: (_data, _error, { id }) => {
			void Promise.all([
				queryClient.invalidateQueries({ queryKey: queryKeyFactory.lists() }),
				queryClient.invalidateQueries({ queryKey: queryKeyFactory.detail(id) }),
			]);
		},
	});
	return {
		resumeFlowRun,
		resumeFlowRunAsync,
		...rest,
	};
};

export * from "./state-utilities";
