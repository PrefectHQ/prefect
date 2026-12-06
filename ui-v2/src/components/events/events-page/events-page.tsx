import { useQuery } from "@tanstack/react-query";
import { Suspense, useEffect, useState } from "react";
import { buildEventsHistoryQuery } from "@/api/events";
import {
	buildEventsCountFilterFromSearch,
	buildEventsFilterFromSearch,
	type EventsSearchParams,
	getDateRangeFromSearch,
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

export type EventsPageProps = {
	search: EventsSearchParams;
	onSearchChange: (search: Partial<EventsSearchParams>) => void;
};

/**
 * Converts a RichDateRangeSelector value into events search params.
 * Spans are kept relative; every other kind of value ("around", "period",
 * "range") is resolved to a concrete start/end range.
 */
export function dateRangeValueToSearchParams(
	value: DateRangeSelectValue,
): Partial<EventsSearchParams> | null {
	if (value?.type === "span") {
		return { rangeType: "span", seconds: value.seconds };
	}
	const range = mapValueToRange(value);
	if (!range) return null;
	return {
		rangeType: "range",
		start: range.startDate.toISOString(),
		end: range.endDate.toISOString(),
	};
}

export function EventsPage({ search, onSearchChange }: EventsPageProps) {
	// Get the date range using the same logic as the route loader
	// This ensures query keys match and prevents infinite Suspense retries
	const dateRange = getDateRangeFromSearch(search);

	const eventsFilter = buildEventsFilterFromSearch(search);
	const countFilter = buildEventsCountFilterFromSearch({
		...search,
		rangeType: "range",
		start: dateRange.from,
		end: dateRange.to,
	});

	// Create separate filter for type dropdown (without event filter)
	// This ensures all event types are shown regardless of current selection
	const countFilterForTypeDropdown = buildEventsCountFilterFromSearch({
		resource: search.resource,
		rangeType: "range",
		start: dateRange.from,
		end: dateRange.to,
	});

	// Pagination
	const {
		events,
		currentPage,
		totalPages,
		isLoadingNextPage,
		goToNextPage,
		goToPreviousPage,
	} = useEventsPagination({ filter: eventsFilter });

	// Chart histogram data
	const { data: historyData } = useQuery(buildEventsHistoryQuery(countFilter));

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
							value={
								search.rangeType === "range" && search.start && search.end
									? {
											type: "range",
											startDate: new Date(search.start),
											endDate: new Date(search.end),
										}
									: { type: "span", seconds: search.seconds ?? -86400 }
							}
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
