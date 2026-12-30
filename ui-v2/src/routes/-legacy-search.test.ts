import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { createAppRouter } from "@/router";

/** Opens a link in the app and returns the search params that the page reads. */
const openLink = async (url: string) => {
	const router = createAppRouter({
		queryClient: new QueryClient({
			defaultOptions: { queries: { retry: false } },
		}),
		history: createMemoryHistory({ initialEntries: [url] }),
	});
	await router.load();
	return router.state.matches.at(-1)?.search;
};

describe("V1 dashboard links", () => {
	it("keeps every filter", async () => {
		const search = await openLink(
			"/dashboard?tags=prod&tags=2024&hide-subflows=true&flow-run-state=running&type=span&seconds=-3600",
		);
		expect(search).toEqual({
			tags: ["prod", "2024"],
			hideSubflows: true,
			tab: "RUNNING-PENDING-CANCELLING",
			rangeType: "span",
			seconds: -3600,
		});
	});

	it.each([
		["tags=prod", ["prod"]],
		["tags=2024", ["2024"]],
		["tags=1.0", ["1.0"]],
		["tags=true", ["true"]],
		["tags=true&tags=1.0", ["true", "1.0"]],
	])("keeps the exact tags in %s", async (query, tags) => {
		expect(await openLink(`/dashboard?${query}`)).toMatchObject({ tags });
	});

	it.each([
		["type=period&period=Today", { rangeType: "period", period: "Today" }],
		[
			"type=range&startDate=2026-12-01T00:00:00.000Z&endDate=2026-12-02T00:00:00.000Z",
			{
				rangeType: "range",
				start: "2026-12-01T00:00:00.000Z",
				end: "2026-12-02T00:00:00.000Z",
			},
		],
		[
			"type=around&date=2026-12-01T12:00:00.000Z&quantity=1&unit=hour",
			{
				rangeType: "around",
				aroundDate: "2026-12-01T12:00:00.000Z",
				aroundQuantity: 1,
				aroundUnit: "hour",
			},
		],
		[
			"type=around&date=2026-12-01T12:00:00.000Z&quantity=-1&unit=hour",
			{
				rangeType: "around",
				aroundDate: "2026-12-01T12:00:00.000Z",
				aroundQuantity: 1,
				aroundUnit: "hour",
			},
		],
	])("keeps the date range %s", async (query, expected) => {
		const search = await openLink(`/dashboard?${query}`);
		expect(search).toEqual({ seconds: -86400, ...expected });
	});

	it("ignores values that the dashboard does not support", async () => {
		const search = await openLink(
			"/dashboard?tags=prod&flow-run-state=nope&type=range&startDate=nope",
		);
		expect(search).toEqual({ tags: ["prod"], seconds: -86400 });
	});

	it("leaves current links unchanged", async () => {
		const query =
			"tags=%5B%22prod%22%5D&hideSubflows=true&tab=COMPLETED&rangeType=span&seconds=-3600";
		expect(await openLink(`/dashboard?${query}`)).toEqual({
			tags: ["prod"],
			hideSubflows: true,
			tab: "COMPLETED",
			rangeType: "span",
			seconds: -3600,
		});
	});
});

describe("V1 flows links", () => {
	it("keeps every filter", async () => {
		const search = await openLink(
			"/flows?flows.nameLike=etl&flowRuns.tags.name=prod&flowRuns.tags.name=2024&sort=CREATED_DESC&page=2&limit=25",
		);
		expect(search).toEqual({
			name: "etl",
			tags: ["prod", "2024"],
			sort: "CREATED_DESC",
			page: 2,
			limit: 25,
		});
	});

	it.each([
		["flows.nameLike=2024", { name: "2024" }],
		["flows.nameLike=1.0", { name: "1.0" }],
		["flowRuns.tags.name=1.0", { tags: ["1.0"] }],
		["flowRuns.tags.name=prod", { tags: ["prod"] }],
	])("keeps the single filter in %s", async (query, expected) => {
		expect(await openLink(`/flows?${query}`)).toMatchObject(expected);
	});

	it("leaves current links unchanged", async () => {
		const search = await openLink("/flows?name=etl&tags=%5B%22prod%22%5D");
		expect(search).toMatchObject({ name: "etl", tags: ["prod"] });
	});
});

describe("V1 deployments links", () => {
	it("keeps every filter", async () => {
		const search = await openLink(
			"/deployments?deployments.flowOrDeploymentNameLike=etl&deployments.tags.name=prod&deployments.tags.name=2024&sort=UPDATED_DESC&page=2&limit=25",
		);
		expect(search).toEqual({
			flowOrDeploymentName: "etl",
			tags: ["prod", "2024"],
			sort: "UPDATED_DESC",
			page: 2,
			limit: 25,
		});
	});

	it.each([
		[
			"deployments.flowOrDeploymentNameLike=2024",
			{ flowOrDeploymentName: "2024" },
		],
		[
			"deployments.flowOrDeploymentNameLike=1.0",
			{ flowOrDeploymentName: "1.0" },
		],
		["deployments.tags.name=1.0", { tags: ["1.0"] }],
		["deployments.tags.name=prod", { tags: ["prod"] }],
	])("keeps the single filter in %s", async (query, expected) => {
		expect(await openLink(`/deployments?${query}`)).toMatchObject(expected);
	});

	it("leaves current links unchanged", async () => {
		const search = await openLink(
			"/deployments?flowOrDeploymentName=etl&tags=%5B%22prod%22%5D",
		);
		expect(search).toMatchObject({
			flowOrDeploymentName: "etl",
			tags: ["prod"],
		});
	});
});

describe("V1 event links", () => {
	it("validates the historical range before login builds the return URL", async () => {
		const { Route } = await import("./events");
		const schema = Route.options.validateSearch;
		if (!schema || !("parse" in schema))
			throw new Error("Missing event schema");
		expect(
			schema.parse({
				type: "range",
				startDate: "2026-12-01",
				endDate: "2026-12-02",
			}),
		).toEqual({
			rangeType: "range",
			start: "2026-12-01T00:00:00.000Z",
			end: "2026-12-02T00:00:00.000Z",
		});
	});
	it.each([
		[
			"type=range&startDate=2026-12-01T00:00:00Z&endDate=2026-12-02T00:00:00Z",
			{
				rangeType: "range",
				start: "2026-12-01T00:00:00.000Z",
				end: "2026-12-02T00:00:00.000Z",
			},
		],
		[
			"type=around&date=2026-12-01T12:00:00Z&quantity=1&unit=hour",
			{
				rangeType: "range",
				start: "2026-12-01T11:00:00.000Z",
				end: "2026-12-01T13:00:00.000Z",
			},
		],
		["type=period&period=Today", { rangeType: "period", period: "Today" }],
		["type=span&seconds=-7200", { rangeType: "span", seconds: -7200 }],
		[
			"type=period&period=Today&rangeType=span&seconds=-60",
			{ rangeType: "span", seconds: -60 },
		],
		["type=range&startDate=nope", { rangeType: "span", seconds: -86400 }],
	])("preserves the resource and dates for %s", async (query, expected) => {
		expect(
			await openLink(`/events?resource=prefect.flow.abc&${query}`),
		).toMatchObject({ resource: ["prefect.flow.abc"], ...expected });
	});
});
