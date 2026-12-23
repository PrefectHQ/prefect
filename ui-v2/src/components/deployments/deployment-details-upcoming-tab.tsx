import { useSuspenseQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { useCallback, useMemo } from "react";
import type { Deployment } from "@/api/deployments";
import type { StateType } from "@/api/flow-runs/constants";
import { usePaginateFlowRunswithFlows } from "@/api/flow-runs/use-paginate-flow-runs-with-flows";
import { buildUiSettingsQuery } from "@/api/ui-settings";
import {
	FlowRunsFilters,
	FlowRunsList,
	FlowRunsPagination,
	FlowRunsRowCount,
	type PaginationState,
	type SortFilters,
	useFlowRunsSelectedRows,
} from "@/components/flow-runs/flow-runs-list";
import { buildStateFilter } from "@/components/flow-runs/flow-runs-list/flow-runs-filters/state-filter-utils";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import {
	Popover,
	PopoverContent,
	PopoverTrigger,
} from "@/components/ui/popover";
import { secondsToString } from "@/utils/seconds";

const routeApi = getRouteApi("/deployments/deployment/$id");

type DeploymentDetailsUpcomingTabProps = {
	deployment: Deployment;
};

export const DeploymentDetailsUpcomingTab = ({
	deployment,
}: DeploymentDetailsUpcomingTabProps) => {
	const [selectedRows, setSelectedRows, { clearSet, onSelectRow }] =
		useFlowRunsSelectedRows();
	const [pagination, onChangePagination] = usePagination();
	const [search, setSearch] = useSearch();
	const [sort, setSort] = useSort();
	const [filter, setFilter, stateTypes, setStateTypes] = useFilter();
	const resetFilters = useResetFilters();
	const { data: uiSettings } = useSuspenseQuery(buildUiSettingsQuery());
	const schedulerLookahead = uiSettings.schedulerLookahead;

	const { data } = usePaginateFlowRunswithFlows({
		deployments: {
			operator: "and_",
			id: { any_: [deployment.id] },
		},
		flow_runs: {
			name: { like_: search || undefined },
			state: buildStateFilter(filter, stateTypes),
			operator: "and_",
		},
		limit: pagination.limit,
		page: pagination.page,
		sort,
	});

	const dataWithDeployment = useMemo(() => {
		if (!data) {
			return undefined;
		}
		return {
			...data,
			results: data.results.map((flowRun) => ({ ...flowRun, deployment })),
		};
	}, [data, deployment]);

	const handleResetFilters = !resetFilters
		? undefined
		: () => {
				resetFilters();
				clearSet();
			};

	return (
		<div className="flex flex-col gap-2">
			<div className="flex flex-wrap items-center justify-between gap-2">
				<div className="flex items-center gap-1">
					<FlowRunsRowCount
						count={dataWithDeployment?.count}
						results={dataWithDeployment?.results}
						selectedRows={selectedRows}
						setSelectedRows={setSelectedRows}
					/>
					<Popover>
						<PopoverTrigger asChild>
							<Button
								type="button"
								variant="ghost"
								aria-label="Scheduled run lookahead"
								className="size-7 p-0 text-muted-foreground"
							>
								<Icon id="Info" className="size-4" />
							</Button>
						</PopoverTrigger>
						<PopoverContent
							align="start"
							aria-label="Scheduled run lookahead"
							className="max-w-xs"
						>
							<div className="space-y-2">
								<p>
									{schedulerLookahead
										? `Prefect schedules the next ${formatRunCount(schedulerLookahead.minRuns)}, adding more if needed to cover the next ${formatLookaheadDuration(schedulerLookahead.minScheduledTimeSeconds)}. It stops at ${formatRunCount(schedulerLookahead.maxRuns)} or ${formatLookaheadDuration(schedulerLookahead.maxScheduledTimeSeconds)} ahead, whichever comes first.`
										: "Prefect's scheduler uses the configured lookahead limits."}
								</p>
								<p>
									<a
										href="https://docs.prefect.io/v3/concepts/schedules#how-scheduling-works"
										target="_blank"
										rel="noreferrer"
										className="text-link hover:text-link-hover hover:underline"
									>
										How to change scheduling limits
									</a>
								</p>
							</div>
						</PopoverContent>
					</Popover>
				</div>
				<FlowRunsFilters
					search={{ value: search, onChange: setSearch }}
					sort={{ value: sort, onSelect: setSort }}
					stateTypeFilter={{
						value: new Set(stateTypes),
						onSelect: setStateTypes,
					}}
					stateFilter={{
						value: new Set(filter),
						onSelect: setFilter,
					}}
				/>
			</div>

			<FlowRunsList
				flowRuns={dataWithDeployment?.results}
				selectedRows={selectedRows}
				onSelect={onSelectRow}
				onClearFilters={handleResetFilters}
			/>

			{dataWithDeployment && dataWithDeployment.results.length > 0 && (
				<FlowRunsPagination
					count={dataWithDeployment.count}
					pagination={pagination}
					onChangePagination={onChangePagination}
					pages={dataWithDeployment.pages}
				/>
			)}
		</div>
	);
};

/** Keep singular values grammatical in the scheduler help text. */
function formatRunCount(count: number) {
	return `${count} ${count === 1 ? "run" : "runs"}`;
}

/** Display zero explicitly instead of returning an empty duration. */
function formatLookaheadDuration(seconds: number) {
	return secondsToString(seconds) || "0 seconds";
}

function useResetFilters() {
	const { upcoming } = routeApi.useSearch();
	const navigate = routeApi.useNavigate();
	const resetFilters = useCallback(() => {
		void navigate({
			to: ".",
			search: (prev) => ({
				...prev,
				upcoming: undefined,
			}),
			replace: true,
		});
	}, [navigate]);
	const hasFiltersApplied = useMemo(() => Boolean(upcoming), [upcoming]);

	return hasFiltersApplied ? resetFilters : undefined;
}

function usePagination() {
	const { upcoming } = routeApi.useSearch();
	const navigate = routeApi.useNavigate();

	const onChangePagination = useCallback(
		(pagination?: PaginationState) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					upcoming: {
						...upcoming,
						...pagination,
					},
				}),
				replace: true,
			});
		},
		[navigate, upcoming],
	);

	const pagination = useMemo(() => {
		return {
			page: upcoming?.page ?? 1,
			limit: upcoming?.limit ?? 5,
		};
	}, [upcoming?.limit, upcoming?.page]);

	return [pagination, onChangePagination] as const;
}

function useSearch() {
	const { upcoming } = routeApi.useSearch();
	const navigate = routeApi.useNavigate();

	const onSearch = useCallback(
		(value?: string) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					upcoming: {
						...upcoming,
						page: 1,
						flowRuns: {
							...upcoming?.flowRuns,
							name: value,
						},
					},
				}),
				replace: true,
			});
		},
		[navigate, upcoming],
	);
	const search = useMemo(
		() => upcoming?.flowRuns?.name ?? "",
		[upcoming?.flowRuns?.name],
	);
	return [search, onSearch] as const;
}

function useSort() {
	const { upcoming } = routeApi.useSearch();
	const navigate = routeApi.useNavigate();

	const onSort = useCallback(
		(value?: SortFilters) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					upcoming: {
						...upcoming,
						sort: value,
					},
				}),
				replace: true,
			});
		},
		[navigate, upcoming],
	);
	const sort = useMemo(
		() => upcoming?.sort ?? "START_TIME_ASC",
		[upcoming?.sort],
	);
	return [sort, onSort] as const;
}

function useFilter() {
	const { upcoming } = routeApi.useSearch();
	const navigate = routeApi.useNavigate();

	const flowRuns = upcoming?.flowRuns;
	const filter = useMemo(() => flowRuns?.state ?? [], [flowRuns]);
	const stateTypes = useMemo<StateType[]>(
		() =>
			flowRuns?.stateTypes ??
			(flowRuns?.state === undefined ? ["SCHEDULED"] : []),
		[flowRuns],
	);

	const onFilter = useCallback(
		(value?: Set<string>) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					upcoming: {
						...upcoming,
						page: 1,
						flowRuns: {
							...upcoming?.flowRuns,
							state: value ? Array.from(value) : undefined,
							stateTypes,
						},
					},
				}),
				replace: true,
			});
		},
		[navigate, upcoming, stateTypes],
	);

	const setStateTypes = useCallback(
		(types: Set<StateType>) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					upcoming: {
						...prev.upcoming,
						page: 1,
						flowRuns: {
							...prev.upcoming?.flowRuns,
							state: filter,
							stateTypes: [...types],
						},
					},
				}),
				replace: true,
			});
		},
		[navigate, filter],
	);
	return [filter, onFilter, stateTypes, setStateTypes] as const;
}
