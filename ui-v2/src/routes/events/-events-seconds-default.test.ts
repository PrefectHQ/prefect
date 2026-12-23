import { describe, expect, it } from "vitest";
import { Route } from "./index";

const validateSearch = (search: Record<string, unknown>) =>
	(
		Route.options.validateSearch as unknown as {
			parse: (search: Record<string, unknown>) => Record<string, unknown>;
		}
	).parse(search);

describe("events search params `seconds` default", () => {
	it("defaults to the last 24 hours on a fresh page", () => {
		expect(validateSearch({})).toMatchObject({
			rangeType: "span",
			seconds: -86400,
		});
	});

	it("keeps an explicit span", () => {
		expect(
			validateSearch({ rangeType: "span", seconds: -2592000 }),
		).toMatchObject({ seconds: -2592000 });
	});

	it("does not add `seconds` for Today", () => {
		const result = validateSearch({ rangeType: "period", period: "Today" });
		expect(result).toMatchObject({ rangeType: "period", period: "Today" });
		expect(result).not.toHaveProperty("seconds");
	});

	it("does not add `seconds` for a range", () => {
		const result = validateSearch({
			rangeType: "range",
			start: "2026-01-01T00:00:00.000Z",
			end: "2026-01-02T00:00:00.000Z",
		});
		expect(result).not.toHaveProperty("seconds");
	});
});
