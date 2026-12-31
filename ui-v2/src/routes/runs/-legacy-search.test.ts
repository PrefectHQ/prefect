import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory } from "@tanstack/react-router";
import { describe, expect, it, vi } from "vitest";
import {
	filterValuesToUrlParams,
	urlParamsToFilterValues,
} from "@/components/runs/use-runs-saved-filters";
import { createAppRouter } from "@/router";
import {
	buildHistoryFilter,
	buildPaginationBody,
	buildTaskRunsPaginationBody,
	searchParams,
} from "./index";

const openRuns = async (url: string) => {
	const router = createAppRouter({
		queryClient: new QueryClient({
			defaultOptions: { queries: { retry: false } },
		}),
		history: createMemoryHistory({ initialEntries: [url] }),
	});
	await router.load();
	return router.state.location;
};

describe("V1 runs links", () => {
	it.each(["/runs", "/flow-runs"])(
		"keeps every filter from a V1 %s link",
		async (path) => {
			const { pathname, search } = await openRuns(
				`${path}?flow=flow-1&flow=flow-2&deployment=deployment-1&workPool=my-pool&workQueue=default&tag=prod&tag=2024&state=Failed&state=Crashed&flow-runs-sort=NAME_ASC&flow-runs-page=2&hide-subflows=true&flow-run-search=nightly`,
			);

			expect(pathname).toBe("/runs");
			expect(search).toMatchObject({
				flows: "flow-1,flow-2",
				deployments: "deployment-1",
				"work-pools": "my-pool",
				tags: "prod,2024",
				state: ["Failed", "Crashed"],
				sort: "NAME_ASC",
				page: 2,
				"hide-subflows": true,
				"flow-run-search": "nightly",
			});
			for (const key of ["flow", "deployment", "workPool", "workQueue", "tag"])
				expect(search).not.toHaveProperty(key);
		},
	);

	it.each([
		["type=span&seconds=-86400", { range: "past-24-hours" }],
		["type=period&period=Today", { range: "today" }],
		[
			"type=range&startDate=2026-12-01T00:00:00.000Z&endDate=2026-12-02T00:00:00.000Z",
			{ start: "2026-12-01T00:00:00.000Z", end: "2026-12-02T00:00:00.000Z" },
		],
		[
			"type=around&date=2026-12-01T12:00:00.000Z&quantity=1&unit=hour",
			{ start: "2026-12-01T11:00:00.000Z", end: "2026-12-01T13:00:00.000Z" },
		],
	])("keeps the V1 date range %s", async (query, expected) => {
		const { search } = await openRuns(`/runs?${query}`);
		expect(search).toMatchObject(expected);
		expect(search).not.toHaveProperty("type");
	});

	it("ignores V1 values that the runs page does not support", async () => {
		const { search } = await openRuns(
			"/runs?flow=flow-1&flow-runs-sort=ID_DESC&type=range&startDate=nope",
		);
		expect(search).toMatchObject({
			flows: "flow-1",
			sort: "START_TIME_DESC",
			range: "past-7-days",
		});
		expect(search).not.toHaveProperty("start");
	});

	it("keeps the exact text of filters that look like numbers", async () => {
		const { search } = await openRuns(
			"/runs?tag=1.0&workPool=1.0&flow-run-search=1.0",
		);
		expect(search).toMatchObject({
			tags: "1.0",
			"work-pools": "1.0",
			"flow-run-search": "1.0",
		});
	});

	it("leaves current links unchanged", async () => {
		const { search } = await openRuns("/runs?flows=flow-1&range=today");
		expect(search).toEqual({ flows: "flow-1", range: "today" });
	});
});

describe("V1 run query semantics", () => {
	it("keeps all-tag matching and applies dates to the selected run type", async () => {
		const { search } = await openRuns(
			"/runs?tag=prod&tag=east%2Cwest&type=range&startDate=2026-12-01T00:00:00Z&endDate=2026-12-02T00:00:00Z",
		);
		const dates = {
			after_: "2026-12-01T00:00:00.000Z",
			before_: "2026-12-02T00:00:00.000Z",
		};
		const tags = { all_: ["prod", "east,west"] };
		const params = searchParams.parse(search);
		const saved = filterValuesToUrlParams(urlParamsToFilterValues(params));
		for (const filters of [params, saved]) {
			for (const body of [
				buildPaginationBody(filters),
				buildHistoryFilter(filters),
			]) {
				expect(body.flow_runs).toMatchObject({ start_time: dates, tags });
				expect(body.flow_runs?.expected_start_time).toBeUndefined();
				expect(body.flow_runs?.tags?.any_).toBeUndefined();
			}
			const tasks = buildTaskRunsPaginationBody(filters);
			expect(tasks.flow_runs).toBeUndefined();
			expect(tasks.task_runs).toMatchObject({
				expected_start_time: dates,
				tags,
			});
		}
	});

	it("recomputes non-preset spans for each list and chart refresh", async () => {
		const params = searchParams.parse(
			(await openRuns("/flow-runs?type=span&seconds=-7200")).search,
		);
		vi.useFakeTimers();
		try {
			for (const hour of [12, 13]) {
				vi.setSystemTime(new Date(`2026-12-01T${hour}:00:00Z`));
				const dates = {
					after_: `2026-12-01T${hour - 2}:00:00.000Z`,
					before_: `2026-12-01T${hour}:00:00.000Z`,
				};
				expect(buildPaginationBody(params).flow_runs?.start_time).toEqual(
					dates,
				);
				expect(buildHistoryFilter(params).flow_runs?.start_time).toEqual(dates);
				expect(
					buildTaskRunsPaginationBody(params).task_runs?.expected_start_time,
				).toEqual(dates);
			}
		} finally {
			vi.useRealTimers();
		}
	});

	it("keeps native V2 matching on the parent flow", () => {
		const params = searchParams.parse({
			tags: "prod,test",
			range: "past-hour",
		});
		for (const body of [
			buildPaginationBody(params),
			buildHistoryFilter(params),
			buildTaskRunsPaginationBody(params),
		]) {
			expect(body.flow_runs?.tags?.any_).toEqual(["prod", "test"]);
			expect(body.flow_runs?.expected_start_time).toBeDefined();
			expect(body.flow_runs?.start_time).toBeUndefined();
		}
	});
});
