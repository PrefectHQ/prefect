import { z } from "zod";

/** The V1 UI's date range params, which every page with a date range shared. */
export const legacyDateRange = z.discriminatedUnion("type", [
	z.object({ type: z.literal("span"), seconds: z.number() }),
	z.object({
		type: z.literal("range"),
		startDate: z.coerce.date(),
		endDate: z.coerce.date(),
	}),
	z.object({
		type: z.literal("around"),
		date: z.coerce.date(),
		// V1 treated a negative duration as positive.
		quantity: z.number().transform(Math.abs),
		unit: z.enum(["second", "minute", "hour", "day"]),
	}),
	z.object({ type: z.literal("period"), period: z.literal("Today") }),
]);

const LEGACY_FLOW_RUN_STATE_TABS = {
	failed: "FAILED-CRASHED",
	running: "RUNNING-PENDING-CANCELLING",
	completed: "COMPLETED",
	scheduled: "SCHEDULED-PAUSED",
	cancelled: "CANCELLED",
} as const;

type LegacySearch = Record<string, unknown>;

const hasAnyKey = (search: LegacySearch, keys: string[]) =>
	keys.some((key) => key in search);

// The router parses a repeated key into an array.
const legacyText = z.coerce.string().optional();
const toTextList = (value: unknown) =>
	value === undefined ? undefined : [value].flat().map(String);

function convertLegacyDashboardDateRange(search: LegacySearch) {
	const { data } = legacyDateRange.safeParse(search);
	switch (data?.type) {
		case "span":
			return { rangeType: data.type, seconds: data.seconds };
		case "range":
			return {
				rangeType: data.type,
				start: data.startDate.toISOString(),
				end: data.endDate.toISOString(),
			};
		case "around":
			return {
				rangeType: data.type,
				aroundDate: data.date.toISOString(),
				aroundQuantity: data.quantity,
				aroundUnit: data.unit,
			};
		case "period":
			return { rangeType: data.type, period: data.period };
	}
}

// Each function below converts a V1 page's filters to the current search
// params, and returns undefined when the search has no V1 filters.

export function convertLegacyDashboardSearch(search: LegacySearch) {
	if (!hasAnyKey(search, ["type", "hide-subflows", "flow-run-state"])) return;

	return {
		hideSubflows: search["hide-subflows"] === true || undefined,
		tab: z
			.enum(["failed", "running", "completed", "scheduled", "cancelled"])
			.transform((state) => LEGACY_FLOW_RUN_STATE_TABS[state])
			.optional()
			.catch(undefined)
			.parse(search["flow-run-state"]),
		...convertLegacyDashboardDateRange(search),
	};
}

export function convertLegacyFlowsSearch(search: LegacySearch) {
	if (!hasAnyKey(search, ["flows.nameLike", "flowRuns.tags.name"])) return;

	return {
		name: legacyText.parse(search["flows.nameLike"]),
		tags: toTextList(search["flowRuns.tags.name"]),
	};
}

export function convertLegacyDeploymentsSearch(search: LegacySearch) {
	const nameKey = "deployments.flowOrDeploymentNameLike";
	const tagsKey = "deployments.tags.name";
	if (!hasAnyKey(search, [nameKey, tagsKey])) return;

	return {
		flowOrDeploymentName: legacyText.parse(search[nameKey]),
		tags: toTextList(search[tagsKey]),
	};
}
