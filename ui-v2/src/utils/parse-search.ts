import { defaultParseSearch } from "@tanstack/react-router";

// Text params that V1 links can contain. V1 wrote text without JSON encoding.
const V1_TEXT_PARAMS = [
	"deployments.flowOrDeploymentNameLike",
	"deployments.tags.name",
	"flow-run-search",
	"flowRuns.tags.name",
	"flows.nameLike",
	"tag",
	"tags",
	"task-run-search",
	"workPool",
];

/**
 * Parses a query string like TanStack Router does by default, but keeps the
 * text params from V1 links exactly as written. The default parser reads the
 * name `1.0` as the number 1 and the tag `true` as a boolean.
 */
export function parseSearch(searchStr: string): Record<string, unknown> {
	const search: Record<string, unknown> = defaultParseSearch(searchStr);
	const rawParams = new URLSearchParams(searchStr);
	for (const key of V1_TEXT_PARAMS) {
		const rawValues = rawParams.getAll(key);
		if (rawValues.length > 1) {
			search[key] = rawValues;
		} else if (
			rawValues.length === 1 &&
			// Current links JSON-encode text and lists, so those parse correctly.
			typeof search[key] !== "string" &&
			!Array.isArray(search[key])
		) {
			search[key] = rawValues[0];
		}
	}
	return search;
}
