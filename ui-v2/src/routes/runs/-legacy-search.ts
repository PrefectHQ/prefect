import { z } from "zod";
import {
	dateRangeValueToUrlState,
	SORT_FILTERS,
} from "@/components/flow-runs/flow-runs-list";

const LEGACY_KEYS = [
	"flow",
	"deployment",
	"workPool",
	"workQueue",
	"tag",
	"flow-runs-sort",
	"flow-runs-page",
	"type",
];

const legacyDateRange = z.discriminatedUnion("type", [
	z.object({ type: z.literal("span"), seconds: z.number() }),
	z.object({
		type: z.literal("range"),
		startDate: z.coerce.date(),
		endDate: z.coerce.date(),
	}),
	z.object({
		type: z.literal("around"),
		date: z.coerce.date(),
		quantity: z.number(),
		unit: z.enum(["second", "minute", "hour", "day"]),
	}),
	z.object({ type: z.literal("period"), period: z.literal("Today") }),
]);

// V1 repeated a key for each value, which the router parses into an array.
const joinValues = (value: unknown) => [value].flat().join(",");

/**
 * Converts the V1 UI's runs page filters to the current search params.
 * Returns undefined when the search has no V1 filters.
 */
export function convertLegacyRunsSearch(search: Record<string, unknown>) {
	if (!LEGACY_KEYS.some((key) => key in search)) return undefined;

	const dateRange = legacyDateRange.safeParse(search);
	return {
		flows: joinValues(search.flow),
		deployments: joinValues(search.deployment),
		"work-pools": joinValues(search.workPool),
		tags: joinValues(search.tag),
		sort: z
			.enum(SORT_FILTERS)
			.catch("START_TIME_DESC")
			.parse(search["flow-runs-sort"]),
		page: z.number().int().positive().catch(1).parse(search["flow-runs-page"]),
		// V1 showed the past week when a link had no date range.
		...(dateRange.success
			? dateRangeValueToUrlState(dateRange.data)
			: { range: "past-7-days" as const }),
	};
}
