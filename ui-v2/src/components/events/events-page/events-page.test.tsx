import { describe, expect, it } from "vitest";
import {
	dateRangeValueToSearchParams,
	EventsPage,
	type EventsPageProps,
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
	it("maps a span to span search params", () => {
		expect(
			dateRangeValueToSearchParams({ type: "span", seconds: -3600 }),
		).toEqual({ rangeType: "span", seconds: -3600 });
	});

	it("maps a range to range search params", () => {
		const startDate = new Date("2026-01-01T00:00:00.000Z");
		const endDate = new Date("2026-01-02T00:00:00.000Z");
		expect(
			dateRangeValueToSearchParams({ type: "range", startDate, endDate }),
		).toEqual({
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
		).toEqual({
			rangeType: "range",
			start: "2026-01-01T11:45:00.000Z",
			end: "2026-01-01T12:15:00.000Z",
		});
	});

	it("returns null for a cleared value", () => {
		expect(dateRangeValueToSearchParams(null)).toBeNull();
	});
});
