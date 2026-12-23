import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { EventsFilter } from "@/api/events";
import type { EventsSearchParams } from "@/api/events/filters";
import { createFakeEvent } from "@/mocks";
import {
	dateRangeValueToSearchParams,
	EventsPage,
	type EventsPageProps,
	searchToDateRangeValue,
} from "./events-page";

describe("EventsPage", () => {
	it("exports EventsPage component", () => {
		expect(EventsPage).toBeDefined();
		expect(typeof EventsPage).toBe("function");
	});

	it("has correct prop types", () => {
		const spanSearchProps: EventsPageProps = {
			search: { rangeType: "span", seconds: -86400 },
			onSearchChange: () => {},
		};
		expect(spanSearchProps.search.rangeType).toBe("span");

		const rangeSearchProps: EventsPageProps = {
			search: {
				rangeType: "range",
				start: "2024-01-01T00:00:00.000Z",
				end: "2024-01-02T00:00:00.000Z",
			},
			onSearchChange: () => {},
		};
		expect(rangeSearchProps.search.rangeType).toBe("range");

		const filteredSearchProps: EventsPageProps = {
			search: {
				rangeType: "span",
				seconds: -86400,
				resource: ["prefect.flow.flow-1"],
				events: ["prefect.flow-run."],
			},
			onSearchChange: () => {},
		};
		expect(filteredSearchProps.search.resource).toEqual([
			"prefect.flow.flow-1",
		]);
		expect(filteredSearchProps.search.events).toEqual(["prefect.flow-run."]);
	});
});

describe("dateRangeValueToSearchParams", () => {
	it("maps a span to span search params and clears other kinds", () => {
		expect(
			dateRangeValueToSearchParams({ type: "span", seconds: -3600 }),
		).toEqual({
			rangeType: "span",
			seconds: -3600,
			start: undefined,
			end: undefined,
			period: undefined,
		});
	});

	it("maps a range to range search params", () => {
		const startDate = new Date("2026-01-01T00:00:00.000Z");
		const endDate = new Date("2026-01-02T00:00:00.000Z");
		expect(
			dateRangeValueToSearchParams({ type: "range", startDate, endDate }),
		).toMatchObject({
			rangeType: "range",
			start: startDate.toISOString(),
			end: endDate.toISOString(),
		});
	});

	it("maps an 'around a time' value to a range centered on the date", () => {
		const date = new Date("2026-01-01T12:00:00.000Z");
		expect(
			dateRangeValueToSearchParams({
				type: "around",
				date,
				quantity: 15,
				unit: "minute",
			}),
		).toMatchObject({
			rangeType: "range",
			start: "2026-01-01T11:45:00.000Z",
			end: "2026-01-01T12:15:00.000Z",
			period: undefined,
		});
	});

	it("keeps Today as a period instead of freezing its dates", () => {
		expect(
			dateRangeValueToSearchParams({ type: "period", period: "Today" }),
		).toMatchObject({
			rangeType: "period",
			period: "Today",
			start: undefined,
			end: undefined,
		});
	});

	it("returns null for a cleared value", () => {
		expect(dateRangeValueToSearchParams(null)).toBeNull();
	});
});

describe("searchToDateRangeValue", () => {
	it("defaults to a 24 hour span", () => {
		expect(searchToDateRangeValue({})).toEqual({
			type: "span",
			seconds: -86400,
		});
	});

	it("round-trips spans, ranges and Today", () => {
		const values = [
			{ type: "span", seconds: -3600 },
			{
				type: "range",
				startDate: new Date("2026-01-01T00:00:00.000Z"),
				endDate: new Date("2026-01-02T00:00:00.000Z"),
			},
			{ type: "period", period: "Today" },
		] as const;

		for (const value of values) {
			const params = dateRangeValueToSearchParams(value);
			expect(params).not.toBeNull();
			expect(searchToDateRangeValue(params ?? {})).toEqual(value);
		}
	});
});

describe("EventsPage polling", () => {
	type CapturedRequest = { endpoint: string; since: string; until: string };

	const captureEventRequests = (
		firstPage: {
			events: unknown[];
			total: number;
			next_page: string | null;
		} = {
			events: [],
			total: 0,
			next_page: null,
		},
	) => {
		const requests: CapturedRequest[] = [];
		const capture = (endpoint: string, body: EventsFilter) => {
			requests.push({
				endpoint,
				since: body.filter?.occurred?.since ?? "",
				until: body.filter?.occurred?.until ?? "",
			});
		};
		server.use(
			http.post(buildApiUrl("/events/filter"), async ({ request }) => {
				capture("filter", (await request.json()) as EventsFilter);
				return HttpResponse.json(firstPage);
			}),
			http.post(
				buildApiUrl("/events/count-by/:countable"),
				async ({ request, params }) => {
					capture(
						`count-by/${String(params.countable)}`,
						(await request.json()) as EventsFilter,
					);
					return HttpResponse.json([]);
				},
			),
		);
		return requests;
	};

	const renderEventsPage = (search: EventsSearchParams) => {
		const queryClient = new QueryClient({
			defaultOptions: { queries: { retry: false } },
		});
		const rootRoute = createRootRoute({
			component: () => <EventsPage search={search} onSearchChange={() => {}} />,
		});
		const router = createRouter({
			routeTree: rootRoute,
			history: createMemoryHistory({ initialEntries: ["/"] }),
			context: { queryClient },
		});
		render(<RouterProvider router={router} />, {
			wrapper: createWrapper({ queryClient }),
		});
	};

	// Step through time so React renders between timers, as it would in a browser
	const advance = async (ms: number) => {
		for (let elapsed = 0; elapsed < ms; elapsed += 100) {
			await act(() => vi.advanceTimersByTimeAsync(Math.min(100, ms - elapsed)));
		}
	};

	const endpoints = ["filter", "count-by/time", "count-by/event"];

	const boundsByEndpoint = (requests: CapturedRequest[]) =>
		endpoints.map((endpoint) =>
			requests
				.filter((request) => request.endpoint === endpoint)
				.map(({ since, until }) => ({ since, until })),
		);

	beforeEach(() => {
		vi.useFakeTimers();
	});

	afterEach(() => {
		vi.useRealTimers();
	});

	it.each([
		["a normal day", new Date(2026, 11, 7, 23, 59, 30)],
		["the start of daylight saving time", new Date(2026, 2, 7, 23, 59, 30)],
		["the end of daylight saving time", new Date(2026, 9, 31, 23, 59, 30)],
	])(
		"advances Today after local midnight into %s without a reload",
		async (_, start) => {
			vi.setSystemTime(start);
			const requests = captureEventRequests();
			const today = {
				since: new Date(2026, start.getMonth(), start.getDate()).toISOString(),
				until: new Date(
					2026,
					start.getMonth(),
					start.getDate(),
					23,
					59,
					59,
					999,
				).toISOString(),
			};
			const tomorrow = {
				since: new Date(
					2026,
					start.getMonth(),
					start.getDate() + 1,
				).toISOString(),
				until: new Date(
					2026,
					start.getMonth(),
					start.getDate() + 1,
					23,
					59,
					59,
					999,
				).toISOString(),
			};

			renderEventsPage({ rangeType: "period", period: "Today" });
			await advance(100);

			expect(boundsByEndpoint(requests)).toEqual(endpoints.map(() => [today]));

			const beforeMidnight = requests.length;
			await advance(60_000);
			const afterMidnight = requests.slice(beforeMidnight);

			expect(boundsByEndpoint(afterMidnight)).toEqual(
				endpoints.map(() => [tomorrow]),
			);

			const beforeNextPoll = requests.length;
			await advance(60_000);

			expect(boundsByEndpoint(requests.slice(beforeNextPoll))).toEqual(
				endpoints.map(() => [tomorrow]),
			);
			expect(screen.getByText("Today")).toBeVisible();
		},
	);

	it("advances a past hour span on each poll at minute precision", async () => {
		vi.setSystemTime(new Date("2026-12-07T18:00:30.000Z"));
		const requests = captureEventRequests();

		renderEventsPage({ rangeType: "span", seconds: -3600 });
		await advance(100);

		expect(boundsByEndpoint(requests)).toEqual(
			endpoints.map(() => [
				{
					since: "2026-12-07T17:00:00.000Z",
					until: "2026-12-07T18:00:00.000Z",
				},
			]),
		);

		const beforePoll = requests.length;
		await advance(65_000);

		expect(boundsByEndpoint(requests.slice(beforePoll))).toEqual(
			endpoints.map(() => [
				{
					since: "2026-12-07T17:01:00.000Z",
					until: "2026-12-07T18:01:00.000Z",
				},
			]),
		);

		const beforeNextPoll = requests.length;
		await advance(60_000);

		expect(boundsByEndpoint(requests.slice(beforeNextPoll))).toEqual(
			endpoints.map(() => [
				{
					since: "2026-12-07T17:02:00.000Z",
					until: "2026-12-07T18:02:00.000Z",
				},
			]),
		);
		expect(screen.getByText("Past hour")).toBeVisible();
	});

	it("keeps polling a fixed range with the same bounds", async () => {
		vi.setSystemTime(new Date("2026-12-07T18:00:30.000Z"));
		const requests = captureEventRequests();
		const range = {
			since: "2026-12-07T11:45:00.000Z",
			until: "2026-12-07T12:15:00.000Z",
		};

		renderEventsPage({
			rangeType: "range",
			start: range.since,
			end: range.until,
		});
		await advance(100);
		await advance(120_000);

		expect(boundsByEndpoint(requests)).toEqual(
			endpoints.map(() => [range, range, range]),
		);
	});

	it("stays on a later page while a relative span advances", async () => {
		vi.setSystemTime(new Date("2026-12-07T18:00:30.000Z"));
		captureEventRequests({
			events: [createFakeEvent()],
			total: 100,
			next_page: buildApiUrl("/events/filter/next?page-token=page-2"),
		});
		server.use(
			http.get(buildApiUrl("/events/filter/next"), () =>
				HttpResponse.json({
					events: [createFakeEvent()],
					total: 100,
					next_page: null,
				}),
			),
		);

		renderEventsPage({ rangeType: "span", seconds: -3600 });
		await advance(100);
		fireEvent.click(screen.getByRole("button", { name: "Go to next page" }));
		await advance(100);

		expect(screen.getByText("Page 2 of 2")).toBeVisible();

		await advance(65_000);

		expect(screen.getByText("Page 2 of 2")).toBeVisible();
	});
});
