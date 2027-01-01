import type { ErrorComponentProps } from "@tanstack/react-router";
import { createFileRoute } from "@tanstack/react-router";
import { Suspense } from "react";
import { z } from "zod";
import { categorizeError } from "@/api/error-utils";
import { buildEventsHistoryQuery, buildFilterEventsQuery } from "@/api/events";
import {
	buildEventsCountFilterFromSearch,
	buildEventsFilterFromSearch,
	type EventsSearchParams,
} from "@/api/events/filters";
import { EventsPage } from "@/components/events/events-page";
import { mapValueToRange } from "@/components/ui/date-range-select";
import { RouteErrorState } from "@/components/ui/route-error-state";
import { Skeleton } from "@/components/ui/skeleton";
import { usePageTitle } from "@/hooks/use-page-title";
import { legacyDateRange } from "../-legacy-search";

const filterValues = z
	.union([z.string().transform((value) => [value]), z.array(z.string())])
	.optional();

/**
 * Schema for validating URL search parameters for the events page.
 * Uses `events` (plural) to match the V1 URL param for backward compatibility.
 */
const searchParams = z
	.object({
		resource: filterValues,
		events: filterValues,
		rangeType: z.enum(["span", "range", "period"]).optional().default("span"),
		seconds: z.number().optional(),
		start: z.string().optional(),
		end: z.string().optional(),
		period: z.enum(["Today"]).optional(),
		order: z.enum(["ASC", "DESC"]).optional(),
	})
	// Default to the last 24 hours only for span mode, so `seconds` is not
	// re-added to the URL after switching to another kind of range.
	.transform((search) =>
		search.rangeType === "span" && search.seconds === undefined
			? { ...search, seconds: -86400 }
			: search,
	);

/**
 * Skeleton component shown while the events page is loading.
 * Displays placeholder elements for header, filters, chart, and timeline.
 */
const eventsPageSkeleton = () => {
	return (
		<div className="flex flex-col gap-4">
			{/* Header skeleton */}
			<Skeleton className="h-8 w-48" />
			{/* Filters skeleton */}
			<div className="flex flex-wrap gap-4">
				<Skeleton className="h-10 w-48" />
				<Skeleton className="h-10 w-48" />
				<Skeleton className="h-10 w-48" />
			</div>
			{/* Chart area skeleton */}
			<Skeleton className="h-32 w-full" />
			{/* Timeline area skeleton */}
			<Skeleton className="h-64 w-full" />
		</div>
	);
};

export const Route = createFileRoute("/events/")({
	// Login builds its return URL from validated search before beforeLoad runs.
	validateSearch: z.preprocess((search: Record<string, unknown>) => {
		if ("rangeType" in search) return search;
		const { data } = legacyDateRange.safeParse(search);
		if (!data) return search;
		if (data.type === "period" || data.type === "span")
			return { ...search, rangeType: data.type };
		const range = mapValueToRange(data);
		return range
			? {
					...search,
					rangeType: "range",
					start: range.startDate.toISOString(),
					end: range.endDate.toISOString(),
				}
			: search;
	}, searchParams),
	loaderDeps: ({ search }) => search,
	wrapInSuspense: true,
	pendingComponent: eventsPageSkeleton,
	loader: ({ deps: search, context: { queryClient } }) => {
		const eventsFilter = buildEventsFilterFromSearch(search);
		const countFilter = buildEventsCountFilterFromSearch(search);

		// Prefetch queries without blocking route loading
		void queryClient.prefetchQuery(buildFilterEventsQuery(eventsFilter));
		void queryClient.prefetchQuery(buildEventsHistoryQuery(countFilter));
	},
	errorComponent: function EventsErrorComponent({
		error,
		reset,
	}: ErrorComponentProps) {
		const serverError = categorizeError(error, "Failed to load events");
		if (
			serverError.type !== "server-error" &&
			serverError.type !== "client-error"
		) {
			throw error;
		}
		return (
			<div className="flex flex-col gap-4">
				<div>
					<h1 className="text-2xl font-semibold">Events</h1>
				</div>
				<RouteErrorState error={serverError} onRetry={reset} />
			</div>
		);
	},
	component: function RouteComponent() {
		usePageTitle("Event Feed");
		const EventsPageSkeleton = eventsPageSkeleton;

		const search = Route.useSearch();
		const navigate = Route.useNavigate();

		const handleSearchChange = (updates: Partial<EventsSearchParams>) => {
			void navigate({
				to: ".",
				search: (prev) => ({ ...prev, ...updates }),
				replace: true,
			});
		};

		return (
			<Suspense fallback={<EventsPageSkeleton />}>
				<EventsPage search={search} onSearchChange={handleSearchChange} />
			</Suspense>
		);
	},
});
