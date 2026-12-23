import { describe, expect, it } from "vitest";
import { getFormatDateFns } from "./timeIncrements";

describe("getFormatDateFns", () => {
	const afternoon = new Date(2024, 0, 15, 13, 30, 45);

	it("formats guide labels with a 12-hour clock", () => {
		const formatDateFns = getFormatDateFns("12h");

		expect(formatDateFns.timeByMinutesWithDates(afternoon)).toMatch(
			/^1:30\sPM$/i,
		);
		expect(formatDateFns.timeBySeconds(afternoon)).toMatch(/^1:30:45\sPM$/i);
	});

	it("formats guide labels with a 24-hour clock", () => {
		const formatDateFns = getFormatDateFns("24h");

		expect(formatDateFns.timeByMinutesWithDates(afternoon)).toBe("13:30");
		expect(formatDateFns.timeBySeconds(afternoon)).toBe("13:30:45");
	});

	it("shows midnight as 00:00 on a 24-hour clock", () => {
		const midnight = new Date(2024, 0, 15, 0, 0, 0);
		const formatDateFns = getFormatDateFns("24h");

		expect(formatDateFns.timeByMinutesWithDates(midnight)).toBe(
			`${formatDateFns.date(midnight)}\n00:00`,
		);
	});
});
