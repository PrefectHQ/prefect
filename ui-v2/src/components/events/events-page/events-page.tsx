import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Suspense, useEffect, useState } from "react";
import { buildEventsHistoryQuery } from "@/api/events";
import {
	buildEventsCountFilterFromSearch,
	buildEventsFilterFromSearch,
	type EventsSearchParams,
	getDateRangeFromSearch,
	getDateRangeKind,
} from "@/api/events/filters";
import {
	Breadcrumb,
	BreadcrumbItem,
	BreadcrumbList,
} from "@/components/ui/breadcrumb";
import { Card, CardContent } from "@/components/ui/card";
import {
	type DateRangeSelectValue,
	mapValueToRange,
	RichDateRangeSelector,
} from "@/components/ui/date-range-select";
import {
	EmptyState,
	EmptyStateDescription,
	EmptyStateIcon,
	EmptyStateTitle,
} from "@/components/ui/empty-state";
import { Label } from "@/components/ui/label";
import {
	Pagination,
	PaginationContent,
	PaginationItem,
	PaginationNextButton,
	PaginationPreviousButton,
} from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/utils";
import { InteractiveEventsChart } from "../events-line-chart";
import { EventsResourceFilter } from "../events-resource-filter";
import { EventsTimeline } from "../events-timeline";
import { EventsTypeFilter } from "../events-type-filter";
import { useEventsPagination } from "./use-events-pagination";
import { useRelativeDateRangeRefresh } from "./use-relative-date-range-refresh";

export type EventsPageProps = {
	search: EventsSearchParams;
	onSearchChange: (search: Partial<EventsSearchParams>) => void;
};

const CLEARED_DATE_PARAMS = {
	seconds: undefined,
	start: undefined,
	end: undefined,
	period: undefined,
} satisfies Partial<EventsSearchParams>;

/**
 * Converts a RichDateRangeSelector value into events search params.
 * Spans and periods are stored as chosen, so a period like "Today" is
 * re-resolved each time the URL is loaded. Anything else (e.g. "around a time")
 * becomes a concrete range. Params of other kinds are cleared.
 */
export function dateRangeValueToSearchParams(
	value: DateRangeSelectValue,
): Partial<EventsSearchParams> | null {
	switch (value?.type) {
		case "span":
			return {
				...CLEARED_DATE_PARAMS,
				rangeType: "span",
				seconds: value.seconds,
			};
		case "range":
			return {
				...CLEARED_DATE_PARAMS,
				rangeType: "range",
				start: value.startDate.toISOString(),
				end: value.endDate.toISOString(),
			};
		case "period":
			return {
				...CLEARED_DATE_PARAMS,
				rangeType: "period",
				period: value.period,
			};
		default: {
			const range = mapValueToRange(value);
			if (!range) return null;
			return {
				...CLEARED_DATE_PARAMS,
				rangeType: "range",
				start: range.startDate.toISOString(),
				end: range.endDate.toISOString(),
			};
		}
	}
}

/**
 * Converts events search params back into the value shown by the
 * RichDateRangeSelector. Inverse of `dateRangeValueToSearchParams`.
 */
export function searchToDateRangeValue(
	search: EventsSearchParams,
): DateRangeSelectValue {
	if (search.rangeType === "range" && search.start && search.end) {
		return {
			type: "range",
			startDate: new Date(search.start),
			endDate: new Date(search.end),
		};
	}
	if (search.rangeType === "period" && search.period) {
		return { type: "period", period: search.period };
	}
	return { type: "span", seconds: search.seconds ?? -86400 };
}

export function EventsPage({ search, onSearchChange }: EventsPageProps) {
	// Get the date range using the same logic as the route loader
	// This ensures query keys match and prevents infinite Suspense retries
	const dateRange = getDateRangeFromSearch(search);

	const resolvedSearch: EventsSearchParams = {
		...search,
		rangeType: "range",
		start: dateRange.from,
		end: dateRange.to,
	};
	const eventsFilter = buildEventsFilterFromSearch(resolvedSearch);
	const countFilter = buildEventsCountFilterFromSearch(resolvedSearch);

	// Create separate filter for type dropdown (without event filter)
	// This ensures all event types are shown regardless of current selection
	const countFilterForTypeDropdown = buildEventsCountFilterFromSearch({
		resource: search.resource,
		rangeType: "range",
		start: dateRange.from,
		end: dateRange.to,
	});

	// Spans are polled by `useRelativeDateRangeRefresh` moving their bounds
	const refetchInterval =
		getDateRangeKind(search) === "span" ? false : undefined;

	// Pagination
	const {
		events,
		currentPage,
		totalPages,
		isLoadingNextPage,
		goToNextPage,
		goToPreviousPage,
	} = useEventsPagination({ filter: eventsFilter, refetchInterval });

	// Keep later pages in place instead of resetting them as the range moves
	useRelativeDateRangeRefresh({
		search,
		dateRange,
		enabled: currentPage === 1,
	});

	// Chart histogram data
	const { data: historyData } = useQuery({
		...buildEventsHistoryQuery(countFilter, refetchInterval),
		placeholderData: keepPreviousData,
	});

	// Handlers - using correct property names that match EventsSearchParams
	const handleResourceIdsChange = (resourceIds: string[]) => {
		onSearchChange({ resource: resourceIds });
	};

	const handleEventTypesChange = (eventPrefixes: string[]) => {
		onSearchChange({ events: eventPrefixes });
	};

	const handleDateRangeChange = (value: DateRangeSelectValue) => {
		const params = dateRangeValueToSearchParams(value);
		if (params) onSearchChange(params);
	};

	const handleChartSelectionChange = (start: Date, end: Date) => {
		onSearchChange({
			rangeType: "range",
			start: start.toISOString(),
			end: end.toISOString(),
		});
	};

	// Sticky chart behavior
	const [isChartSticky, setIsChartSticky] = useState(false);

	useEffect(() => {
		const handleScroll = () => {
			// Chart becomes sticky when scrolled past 100px
			setIsChartSticky(window.scrollY > 100);
		};

		window.addEventListener("scroll", handleScroll);
		return () => window.removeEventListener("scroll", handleScroll);
	}, []);

	return (
		<div className="flex flex-col gap-4">
			<div className="flex items-center justify-between">
				<div className="flex items-center gap-2">
					<Breadcrumb>
						<BreadcrumbList>
							<BreadcrumbItem className="text-xl font-semibold">
								Event Feed
							</BreadcrumbItem>
						</BreadcrumbList>
					</Breadcrumb>
				</div>
			</div>

			{/* Filters */}
			<div className="grid grid-cols-1 gap-4 sm:grid-cols-[2fr_1fr]">
				<div className="flex flex-col gap-1">
					<Label>Resource</Label>
					<Suspense fallback={<Skeleton className="h-10 w-full" />}>
						<EventsResourceFilter
							selectedResourceIds={search.resource ?? []}
							onResourceIdsChange={handleResourceIdsChange}
						/>
					</Suspense>
				</div>
				<div className="flex flex-col gap-1">
					<Label>Events</Label>
					<Suspense fallback={<Skeleton className="h-10 w-full" />}>
						<EventsTypeFilter
							filter={countFilterForTypeDropdown}
							selectedEventTypes={search.events ?? []}
							onEventTypesChange={handleEventTypesChange}
							refetchInterval={refetchInterval}
						/>
					</Suspense>
				</div>
			</div>

			{/* Chart - sticky when scrolling */}
			<Card
				className={cn(
					"sticky top-0 z-10 transition-shadow",
					isChartSticky && "shadow-lg",
				)}
			>
				<CardContent className="pt-6">
					<InteractiveEventsChart
						data={historyData ?? []}
						className="h-32"
						startDate={new Date(dateRange.from)}
						endDate={new Date(dateRange.to)}
						onSelectionChange={handleChartSelectionChange}
					/>
					<div className="flex justify-center pt-3">
						<RichDateRangeSelector
							value={searchToDateRangeValue(search)}
							onValueChange={handleDateRangeChange}
						/>
					</div>
				</CardContent>
			</Card>

			{/* Events timeline or empty state */}
			{events.length === 0 ? (
				<EmptyState>
					<EmptyStateIcon id="Calendar" />
					<EmptyStateTitle>No events found</EmptyStateTitle>
					<EmptyStateDescription>
						No events match your current filters. Try adjusting your date range
						or filters.
					</EmptyStateDescription>
				</EmptyState>
			) : (
				<>
					<EventsTimeline events={events} />

					{/* Pagination */}
					{totalPages > 1 && (
						<div className="flex items-center justify-center gap-2">
							<Pagination>
								<PaginationContent>
									<PaginationItem>
										<PaginationPreviousButton
											onClick={goToPreviousPage}
											disabled={currentPage <= 1}
										/>
									</PaginationItem>
									<PaginationItem>
										<p className="text-sm px-2">
											Page {currentPage} of {totalPages}
										</p>
									</PaginationItem>
									<PaginationItem>
										<PaginationNextButton
											onClick={goToNextPage}
											disabled={currentPage >= totalPages}
										/>
									</PaginationItem>
								</PaginationContent>
							</Pagination>
						</div>
					)}

					{isLoadingNextPage && (
						<div className="flex justify-center py-4">
							<Skeleton className="h-8 w-32" />
						</div>
					)}
				</>
			)}
		</div>
	);
}
