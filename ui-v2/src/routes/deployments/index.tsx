import { useQuery, useSuspenseQuery } from "@tanstack/react-query";
import type { ErrorComponentProps } from "@tanstack/react-router";
import { createFileRoute, redirect } from "@tanstack/react-router";
import type {
	ColumnFiltersState,
	PaginationState,
} from "@tanstack/react-table";
import { useCallback, useMemo } from "react";
import { z } from "zod";
import { buildCountDeploymentsQuery } from "@/api/deployments";
import {
	prefetchPinnedFirstDeployments,
	usePinnedFirstDeployments,
} from "@/api/deployments/use-pinned-first-deployments";
import { categorizeError } from "@/api/error-utils";
import { buildListFlowsQuery } from "@/api/flows";
import type { components } from "@/api/prefect";
import { DeploymentsDataTable } from "@/components/deployments/data-table";
import { DeploymentsEmptyState } from "@/components/deployments/empty-state";
import { DeploymentsPageHeader } from "@/components/deployments/header";
import {
	getPinnedDeploymentIds,
	usePinnedDeployments,
} from "@/components/deployments/pinned-deployments";
import { PrefectLoading } from "@/components/ui/loading";
import { RouteErrorState } from "@/components/ui/route-error-state";
import { usePageSizePreference } from "@/hooks/use-page-size-preference";
import { usePageTitle } from "@/hooks/use-page-title";
import { convertLegacyDeploymentsSearch } from "../-legacy-search";

/**
 * Schema for validating URL search parameters for the variables page.
 * @property {number} page - The page number to display. Must be positive. Defaults to 1.
 * @property {number} limit - The maximum number of items to return. Must be positive. Defaults to 10.
 */
const searchParams = z.object({
	page: z.number().int().positive().optional().default(1).catch(1),
	limit: z.number().int().positive().optional().catch(undefined),
	sort: z
		.enum(["NAME_ASC", "NAME_DESC", "CREATED_DESC", "UPDATED_DESC", "ID_DESC"])
		.optional()
		.default("NAME_ASC")
		.catch("NAME_ASC"),
	flowOrDeploymentName: z.string().optional().catch(""),
	tags: z.array(z.string()).optional().catch([]),
});

/**
 * Builds the page, sort, and filter options for the deployments list from search params
 *
 * @param search - Optional validated search parameters containing page and limit
 *
 * @example
 * ```ts
 * const options = buildListOptions({ page: 2, limit: 25 })
 * // Returns { page: 2, limit: 25, sort: "NAME_ASC", deployments: { ... } }
 * ```
 */
const buildListOptions = (search?: z.infer<typeof searchParams>) => ({
	page: search?.page ?? 1,
	limit: search?.limit ?? 10,
	sort: search?.sort ?? "NAME_ASC",
	deployments: {
		operator: "and_" as const,
		flow_or_deployment_name: { like_: search?.flowOrDeploymentName ?? "" },
		tags: { operator: "and_" as const, all_: search?.tags ?? [] },
	},
});

export const Route = createFileRoute("/deployments/")({
	validateSearch: searchParams,
	component: function RouteComponent() {
		usePageTitle("Deployments");
		const search = Route.useSearch();
		const navigate = Route.useNavigate();
		const [pagination, onPaginationChange] = usePagination();
		const [sort, onSortChange] = useSort();
		const [columnFilters, onColumnFiltersChange] =
			useDeploymentsColumnFilters();

		const { data: deploymentsCount } = useSuspenseQuery(
			buildCountDeploymentsQuery(),
		);

		const { pinnedDeploymentIds } = usePinnedDeployments();
		const {
			deployments,
			count: filteredCount,
			pages: pageCount,
			isPending,
			isPlaceholderData,
			isError,
			error: deploymentsPageError,
			refetch: refetchDeploymentsPage,
		} = usePinnedFirstDeployments({
			...buildListOptions(search),
			pinnedDeploymentIds,
		});

		const onClearFilters = useCallback(() => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					page: 1,
					flowOrDeploymentName: undefined,
					tags: undefined,
				}),
				replace: true,
			});
		}, [navigate]);

		const flowIds = [
			...new Set(deployments.map((deployment) => deployment.flow_id)),
		];

		const { data: flows } = useQuery(
			buildListFlowsQuery(
				{
					flows: {
						operator: "and_",
						id: {
							any_: flowIds,
						},
					},
					offset: 0,
					sort: "NAME_ASC",
				},
				{ enabled: flowIds.length > 0 },
			),
		);

		if (isError) {
			const serverError = categorizeError(
				deploymentsPageError,
				"Failed to load deployments",
			);

			return (
				<div className="flex flex-col gap-4">
					<DeploymentsPageHeader />
					<RouteErrorState
						error={serverError}
						onRetry={() => {
							void refetchDeploymentsPage();
						}}
					/>
				</div>
			);
		}

		const deploymentsWithFlows = deployments.map((deployment) => ({
			...deployment,
			flow: flows?.find((flow) => flow.id === deployment.flow_id),
		}));

		return (
			<div className="flex flex-col gap-4">
				<DeploymentsPageHeader />
				{deploymentsCount === 0 ? (
					<DeploymentsEmptyState />
				) : (
					<DeploymentsDataTable
						deployments={deploymentsWithFlows}
						currentDeploymentsCount={deploymentsCount}
						filteredCount={filteredCount}
						isPending={isPending}
						isPlaceholderData={isPlaceholderData}
						pageCount={pageCount}
						pagination={pagination}
						sort={sort}
						columnFilters={columnFilters}
						onPaginationChange={onPaginationChange}
						onSortChange={onSortChange}
						onColumnFiltersChange={onColumnFiltersChange}
						onClearFilters={onClearFilters}
					/>
				)}
			</div>
		);
	},
	errorComponent: function DeploymentsErrorComponent({
		error,
		reset,
	}: ErrorComponentProps) {
		const serverError = categorizeError(error, "Failed to load deployments");

		// Only handle API errors (server-error, client-error) at route level
		// Let network errors and unknown errors bubble up to root error component
		if (
			serverError.type !== "server-error" &&
			serverError.type !== "client-error"
		) {
			throw error;
		}

		return (
			<div className="flex flex-col gap-4">
				<DeploymentsPageHeader />
				<RouteErrorState error={serverError} onRetry={reset} />
			</div>
		);
	},
	loaderDeps: ({ search }) => buildListOptions(search),
	beforeLoad: ({ search }) => {
		// `search` still holds V1 params because the router keeps unknown keys.
		const legacy = convertLegacyDeploymentsSearch(search);
		if (legacy) {
			redirect({
				to: "/deployments",
				search: { ...searchParams.parse(search), ...legacy },
				replace: true,
				throw: true,
			});
		}
	},
	loader: ({ deps, context }) => {
		// Prefetch without blocking the loader. The list queries use
		// keepPreviousData so the search/filter UI stays interactive and focused
		// while results update.
		void context.queryClient.prefetchQuery(buildCountDeploymentsQuery());

		// In the background, prefetch the flows for the deployments on this page
		// once the list is available.
		void (async () => {
			try {
				const deployments = await prefetchPinnedFirstDeployments(
					context.queryClient,
					{ ...deps, pinnedDeploymentIds: getPinnedDeploymentIds() },
				);
				const flowIds = [
					...new Set(deployments.map((deployment) => deployment.flow_id)),
				];
				if (flowIds.length > 0) {
					void context.queryClient.prefetchQuery(
						buildListFlowsQuery(
							{
								flows: {
									operator: "and_",
									id: {
										any_: flowIds,
									},
								},
								offset: 0,
								sort: "NAME_ASC",
							},
							{ enabled: true },
						),
					);
				}
			} catch {
				// Errors will be handled by the component queries.
			}
		})();
	},
	wrapInSuspense: true,
	pendingComponent: PrefectLoading,
});

/**
 * Hook to manage pagination state and navigation for deployments table
 *
 * Handles conversion between 1-based page numbers in the URL and 0-based indices used by React Table.
 * Updates the URL search parameters when pagination changes.
 *
 * @returns A tuple containing:
 * - pagination: Current pagination state with pageIndex and pageSize
 * - onPaginationChange: Callback to update pagination and navigate with new search params
 */
const usePagination = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onInitializePageSize = useCallback(
		(pageSize: number) => {
			void navigate({
				to: ".",
				search: (prev) => ({ ...prev, limit: pageSize }),
				hash: true,
				replace: true,
			});
		},
		[navigate],
	);

	const effectivePageSize = usePageSizePreference(
		search.limit,
		onInitializePageSize,
	);

	// React Table uses 0-based pagination, so we need to subtract 1 from the page number
	const pageIndex = (search.page ?? 1) - 1;
	const pagination: PaginationState = useMemo(
		() => ({
			pageIndex,
			pageSize: effectivePageSize,
		}),
		[pageIndex, effectivePageSize],
	);

	const onPaginationChange = useCallback(
		(newPagination: PaginationState) => {
			void navigate({
				to: ".",
				search: (prev) => ({
					...prev,
					page: newPagination.pageIndex + 1,
					limit: newPagination.pageSize,
				}),
				replace: true,
			});
		},
		[navigate],
	);

	return [pagination, onPaginationChange] as const;
};

/**
 * Hook to manage sorting state and navigation for deployments table
 *
 * Handles updating the URL search parameters when sort order changes.
 * Returns the current sort value from URL and a callback to update it.
 *
 * @returns A tuple containing:
 * - sort: Current sort value from URL search params
 * - onSortingChange: Callback to update sort and navigate with new search params
 */
const useSort = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();

	const onSortingChange = (sort: components["schemas"]["DeploymentSort"]) => {
		void navigate({
			to: ".",
			search: (prev) => ({ ...prev, sort }),
			replace: true,
		});
	};

	return [search.sort, onSortingChange] as const;
};

const useDeploymentsColumnFilters = () => {
	const search = Route.useSearch();
	const navigate = Route.useNavigate();
	const columnFilters: ColumnFiltersState = useMemo(
		() => [
			{ id: "flowOrDeploymentName", value: search.flowOrDeploymentName },
			{ id: "tags", value: search.tags },
		],
		[search.flowOrDeploymentName, search.tags],
	);

	const onColumnFiltersChange = useCallback(
		(newColumnFilters: ColumnFiltersState) => {
			void navigate({
				to: ".",
				search: (prev) => {
					const flowOrDeploymentName = newColumnFilters.find(
						(filter) => filter.id === "flowOrDeploymentName",
					)?.value as string | undefined;
					const tags = newColumnFilters.find((filter) => filter.id === "tags")
						?.value as string[] | undefined;
					return {
						...prev,
						page: 1,
						flowOrDeploymentName,
						tags,
					};
				},
				replace: true,
			});
		},
		[navigate],
	);

	return [columnFilters, onColumnFiltersChange] as const;
};
