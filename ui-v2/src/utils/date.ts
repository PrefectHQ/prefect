import { differenceInSeconds, format, isBefore } from "date-fns";

import { secondsToApproximateString } from "./seconds";

const dateFormat = "MMM do, yyyy";
const timeFormat = "hh:mm a";
const dateTimeFormat = `${dateFormat} 'at' ${timeFormat}`;

const timeNumericFormat = "hh:mm:ss a";
const timeNumericShortFormat = "hh:mm a";
const dateNumericFormat = "yyyy/MM/dd";
const dateTimeNumericFormat = `${dateNumericFormat} ${timeNumericFormat}`;
const dateTimeNumericShortFormat = `${dateNumericFormat} ${timeNumericShortFormat}`;

export const dateFormats = {
	date: dateFormat,
	time: timeFormat,
	dateTime: dateTimeFormat,
	timeNumeric: timeNumericFormat,
	timeNumericShort: timeNumericShortFormat,
	dateNumeric: dateNumericFormat,
	dateTimeNumeric: dateTimeNumericFormat,
	dateTimeNumericShort: dateTimeNumericShortFormat,
} as const;

type DateFormat = keyof typeof dateFormats;

export const TIME_FORMATS = ["12h", "24h"] as const;

export type TimeFormat = (typeof TIME_FORMATS)[number];

export const TIME_FORMAT_STORAGE_KEY = "prefect-time-format";

function isTimeFormat(value: unknown): value is TimeFormat {
	return TIME_FORMATS.some((timeFormat) => timeFormat === value);
}

/**
 * In-memory copy of a preference that could not be written to localStorage
 * (e.g. private browsing or a full quota), so the choice still applies for
 * the rest of the session.
 */
let unsavedTimeFormat: TimeFormat | null = null;

/**
 * Returns the user's preferred clock ("12h" or "24h"), as saved on the
 * settings page. Defaults to "12h" when nothing valid is saved or
 * localStorage is unavailable.
 */
export function getTimeFormatPreference(): TimeFormat {
	if (unsavedTimeFormat) {
		return unsavedTimeFormat;
	}

	try {
		const item = localStorage.getItem(TIME_FORMAT_STORAGE_KEY);
		const value: unknown = item ? JSON.parse(item) : null;
		return isTimeFormat(value) ? value : "12h";
	} catch {
		return "12h";
	}
}

/**
 * Saves the user's preferred clock. Never throws: if localStorage can't be
 * written, the preference is kept in memory for the current session.
 */
export function setTimeFormatPreference(timeFormat: TimeFormat): void {
	try {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
		unsavedTimeFormat = null;
	} catch {
		unsavedTimeFormat = timeFormat;
	}
}

/**
 * Drops any in-memory preference so the value saved in localStorage is used,
 * e.g. after another tab saved a new preference.
 */
export function clearUnsavedTimeFormatPreference(): void {
	unsavedTimeFormat = null;
}

// 24-hour equivalents of date-fns' localized time tokens (`p`, `pp`, ...).
const LOCALIZED_24_HOUR_TIME_PATTERNS = [
	"HH:mm",
	"HH:mm:ss",
	"HH:mm:ss z",
	"HH:mm:ss zzzz",
] as const;

function localizedTimeTo24Hour(tokens: string): string {
	return LOCALIZED_24_HOUR_TIME_PATTERNS[
		Math.min(tokens.length, LOCALIZED_24_HOUR_TIME_PATTERNS.length) - 1
	];
}

function patternSegmentTo24Hour(segment: string): string {
	return (
		segment
			// AM/PM and day period markers (`a`, `aa`, `b`, `BBBB`, ...), together
			// with the whitespace separating them from the rest of the pattern.
			.replace(/\s+[abB]+|[abB]+\s*/g, "")
			// 12-hour (`h`, `K`) and 1-24 (`k`) hours become 0-23 hours.
			.replace(/[hKk]/g, "H")
			// Combined date and time (`Pp`, `PPPpp`, ...): keep the localized date
			// and use date-fns' (en-US) separator between date and time. This runs
			// last so the inserted `'at'` literal isn't rewritten.
			.replace(/(P+)(p+)/g, (_, date: string, time: string) => {
				const separator = date.length >= 3 ? " 'at' " : ", ";
				return `${date}${separator}${localizedTimeTo24Hour(time)}`;
			})
			// Localized time on its own (`p`, `pp`, ...).
			.replace(/p+/g, (time) => localizedTimeTo24Hour(time))
	);
}

/**
 * Converts a date-fns format pattern that uses a 12-hour clock to the given
 * time format. For "24h", 12-hour tokens (`h`, `hh`, `K`, `k`) become
 * 24-hour tokens (`H`, `HH`), AM/PM markers (`a`, `aa`, `b`, `B`, ...) are
 * removed and localized time tokens (`p`, `pp`, `Pp`, ...) are expanded to
 * 24-hour patterns. Quoted literals such as `'at'` are left untouched.
 */
export function applyTimeFormat(
	pattern: string,
	timeFormat: TimeFormat = getTimeFormatPreference(),
): string {
	if (timeFormat === "12h") {
		return pattern;
	}

	return (
		pattern
			// Split into quoted literals and pattern segments, and only rewrite the latter.
			.split(/('(?:[^']|'')*')/)
			.map((segment) =>
				segment.startsWith("'") ? segment : patternSegmentTo24Hour(segment),
			)
			.join("")
	);
}

/**
 * Formats a date with a date-fns pattern, honoring the user's 12/24-hour
 * clock preference for the time part.
 */
export function formatWithTimeFormat(
	value: Date | number | string,
	pattern: string,
	timeFormat: TimeFormat = getTimeFormatPreference(),
): string {
	const date = typeof value === "string" ? toDate(value) : value;

	return format(date, applyTimeFormat(pattern, timeFormat));
}

/**
 * Whether `Intl` / `toLocaleString` options should use a 12-hour clock.
 */
export function isHour12(
	timeFormat: TimeFormat = getTimeFormatPreference(),
): boolean {
	return timeFormat === "12h";
}

/**
 * `Intl.DateTimeFormat` / `toLocaleString` options for the given clock.
 *
 * Uses `hourCycle: "h23"` rather than `hour12: false` for a 24-hour clock:
 * with `hour12: false`, some locales (including en-US in Chromium and Node)
 * resolve to the "h24" cycle and format midnight as `24:05`.
 */
export function getHourCycleOptions(
	timeFormat: TimeFormat = getTimeFormatPreference(),
): Pick<Intl.DateTimeFormatOptions, "hour12" | "hourCycle"> {
	return timeFormat === "24h" ? { hourCycle: "h23" } : { hour12: true };
}

function toDate(value: Date | string): Date {
	return new Date(value);
}

/**
 * Formats a date with one of the predefined `dateFormats`. Pass `timeFormat`
 * explicitly (e.g. from `useTimeFormat()`) so components re-render when the
 * preference changes; it defaults to the saved preference.
 */
export function formatDate(
	value: Date | string,
	type: DateFormat = "date",
	timeFormat: TimeFormat = getTimeFormatPreference(),
): string {
	return formatWithTimeFormat(value, dateFormats[type], timeFormat);
}

/**
 * Formats a date as a relative time string (e.g., "25s ago" or "in 5m")
 * Uses compact format from secondsToApproximateString
 * @param value - The date to format
 * @param comparedTo - The date to compare against (defaults to now)
 * @returns A compact relative time string like "25s ago" or "in 5m"
 */
export function formatDateTimeRelative(
	value: Date | string,
	comparedTo: Date | string = new Date(),
): string {
	const valueDate = toDate(value);
	const compareDate = toDate(comparedTo);
	const seconds = differenceInSeconds(compareDate, valueDate);
	const past = isBefore(valueDate, compareDate);
	const formatted = secondsToApproximateString(Math.abs(seconds));

	if (past) {
		return `${formatted} ago`;
	}

	return `in ${formatted}`;
}

/**
 * Returns the browser's IANA time zone, or "UTC" when the browser doesn't
 * report one.
 */
export function getLocalTimezone(): string {
	try {
		return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
	} catch {
		return "UTC";
	}
}
