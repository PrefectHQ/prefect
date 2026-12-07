import { describe, expect, it } from "vitest";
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
