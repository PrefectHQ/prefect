import { TIME_FORMATS, type TimeFormat } from "@/utils/date";

/**
 * Persistence for the user's 12/24-hour clock preference. Components read it
 * through `useTimeFormat()`, which subscribes to changes; this module is the
 * external store behind that hook.
 */

export const TIME_FORMAT_STORAGE_KEY = "prefect-time-format";

const DEFAULT_TIME_FORMAT: TimeFormat = "12h";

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
		return isTimeFormat(value) ? value : DEFAULT_TIME_FORMAT;
	} catch {
		return DEFAULT_TIME_FORMAT;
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
