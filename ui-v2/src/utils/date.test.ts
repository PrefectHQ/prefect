import { mockBrowserTimezone } from "@tests/utils/browser";
import { afterEach, describe, expect, test, vi } from "vitest";
import {
	applyTimeFormat,
	formatDate,
	formatWithTimeFormat,
	getHourCycleOptions,
	getLocalTimezone,
	isHour12,
} from "./date";

describe("getLocalTimezone", () => {
	afterEach(() => {
		vi.restoreAllMocks();
	});

	test("returns the browser time zone", () => {
		mockBrowserTimezone("America/Chicago");

		expect(getLocalTimezone()).toBe("America/Chicago");
	});

	test("falls back to UTC when the browser reports no time zone", () => {
		mockBrowserTimezone(undefined);

		expect(getLocalTimezone()).toBe("UTC");
	});

	test("falls back to UTC when resolving the time zone throws", () => {
		vi.spyOn(
			Intl.DateTimeFormat.prototype,
			"resolvedOptions",
		).mockImplementation(() => {
			throw new RangeError("Invalid time zone");
		});

		expect(getLocalTimezone()).toBe("UTC");
	});
});

describe("applyTimeFormat", () => {
	test("leaves patterns unchanged for a 12-hour clock", () => {
		expect(applyTimeFormat("yyyy/MM/dd hh:mm:ss a", "12h")).toBe(
			"yyyy/MM/dd hh:mm:ss a",
		);
	});

	test.each([
		["hh:mm a", "HH:mm"],
		["h:mm:ss a", "H:mm:ss"],
		["yyyy/MM/dd hh:mm:ss a", "yyyy/MM/dd HH:mm:ss"],
		["MMM do, yyyy 'at' hh:mm:ss aa", "MMM do, yyyy 'at' HH:mm:ss"],
		["MMMM d, yyyy 'at' h:mm:ss a", "MMMM d, yyyy 'at' H:mm:ss"],
		["MMM do, yyyy", "MMM do, yyyy"],
	])("converts %s to %s for a 24-hour clock", (pattern, expected) => {
		expect(applyTimeFormat(pattern, "24h")).toBe(expected);
	});

	test("does not change quoted literals", () => {
		expect(applyTimeFormat("'hh a' hh:mm a", "24h")).toBe("'hh a' HH:mm");
	});

	test("keeps escaped single quotes inside literals", () => {
		expect(applyTimeFormat("'o''clock' h a", "24h")).toBe("'o''clock' H");
	});

	test.each([
		["a h:mm", "H:mm"],
		["aaa hh:mm", "HH:mm"],
		["hh:mma", "HH:mm"],
		["h:mm a 'on' MMM d", "H:mm 'on' MMM d"],
		["hh:mm aa, MMM d", "HH:mm, MMM d"],
	])(
		"removes AM/PM markers from %s without leaving stray whitespace",
		(pattern, expected) => {
			expect(applyTimeFormat(pattern, "24h")).toBe(expected);
		},
	);

	test.each([
		["KK:mm a", "HH:mm"],
		["k:mm", "H:mm"],
		["h:mm b", "H:mm"],
		["h:mm BBBB", "H:mm"],
	])("converts other hour and day period tokens: %s", (pattern, expected) => {
		expect(applyTimeFormat(pattern, "24h")).toBe(expected);
	});

	test.each([
		["p", "HH:mm"],
		["pp", "HH:mm:ss"],
		["ppp", "HH:mm:ss z"],
		["pppp", "HH:mm:ss zzzz"],
		["Pp", "P, HH:mm"],
		["PPp", "PP, HH:mm"],
		["PPpp", "PP, HH:mm:ss"],
		["PPPp", "PPP 'at' HH:mm"],
		["PPPPpppp", "PPPP 'at' HH:mm:ss zzzz"],
		["P", "P"],
	])("expands localized time token %s to %s", (pattern, expected) => {
		expect(applyTimeFormat(pattern, "24h")).toBe(expected);
	});
});

describe("formatWithTimeFormat around midnight and noon", () => {
	const midnight = new Date(2024, 0, 15, 0, 5, 9);
	const noon = new Date(2024, 0, 15, 12, 5, 9);

	test.each([
		["hh:mm a", "12h", midnight, "12:05 AM"],
		["hh:mm a", "24h", midnight, "00:05"],
		["h:mm a", "24h", midnight, "0:05"],
		["hh:mm a", "12h", noon, "12:05 PM"],
		["hh:mm a", "24h", noon, "12:05"],
		["pp", "12h", midnight, "12:05:09 AM"],
		["pp", "24h", midnight, "00:05:09"],
		["PPp", "24h", midnight, "Jan 15, 2024, 00:05"],
		["PPp", "12h", midnight, "Jan 15, 2024, 12:05 AM"],
		["KK:mm a", "24h", noon, "12:05"],
		["k:mm", "24h", midnight, "0:05"],
	] as const)(
		"formats %s (%s) for %s as %s",
		(pattern, timeFormat, date, expected) => {
			expect(formatWithTimeFormat(date, pattern, timeFormat)).toBe(expected);
		},
	);
});

describe("getHourCycleOptions", () => {
	const midnight = new Date(2024, 0, 15, 0, 5, 0);

	// `hour12: false` resolves to the "h24" cycle on some ICU versions (e.g.
	// Node 20 / older Chromium), formatting midnight as "24:05".
	test("uses hourCycle h23 rather than hour12: false for a 24-hour clock", () => {
		expect(getHourCycleOptions("24h")).toEqual({ hourCycle: "h23" });
	});

	test("keeps hour12: true for a 12-hour clock", () => {
		expect(getHourCycleOptions("12h")).toEqual({ hour12: true });
	});

	test("formats midnight as 00, not 24, on a 24-hour clock", () => {
		const formatted = midnight.toLocaleTimeString("en-US", {
			hour: "numeric",
			minute: "2-digit",
			...getHourCycleOptions("24h"),
		});

		expect(formatted).toBe("00:05");
	});

	test("formats midnight as 12 AM on a 12-hour clock", () => {
		const formatted = midnight.toLocaleTimeString("en-US", {
			hour: "numeric",
			minute: "2-digit",
			...getHourCycleOptions("12h"),
		});

		expect(formatted).toBe("12:05 AM");
	});
});

describe("formatDate and formatWithTimeFormat", () => {
	const afternoon = new Date(2024, 0, 15, 14, 5, 9);

	test("use a 12-hour clock for 12h", () => {
		expect(formatDate(afternoon, "dateTimeNumeric", "12h")).toBe(
			"2024/01/15 02:05:09 PM",
		);
		expect(formatDate(afternoon, "dateTime", "12h")).toBe(
			"Jan 15th, 2024 at 02:05 PM",
		);
		expect(formatWithTimeFormat(afternoon, "h:mm a", "12h")).toBe("2:05 PM");
		expect(formatWithTimeFormat(afternoon, "hh:mm a", "12h")).toBe("02:05 PM");
		expect(isHour12("12h")).toBe(true);
	});

	test("use a 24-hour clock for 24h", () => {
		expect(formatDate(afternoon, "dateTimeNumeric", "24h")).toBe(
			"2024/01/15 14:05:09",
		);
		expect(formatDate(afternoon, "dateTime", "24h")).toBe(
			"Jan 15th, 2024 at 14:05",
		);
		expect(formatWithTimeFormat(afternoon, "h:mm a", "24h")).toBe("14:05");
		expect(isHour12("24h")).toBe(false);
	});

	test("do not read the saved preference", () => {
		const getItem = vi.spyOn(localStorage, "getItem");

		formatDate(afternoon, "dateTime", "12h");
		formatWithTimeFormat(afternoon, "h:mm a", "24h");

		expect(getItem).not.toHaveBeenCalled();
		getItem.mockRestore();
	});
});
