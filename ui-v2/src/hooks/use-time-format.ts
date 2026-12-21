import { useCallback, useSyncExternalStore } from "react";
import { TIME_FORMATS, type TimeFormat } from "@/utils/date";
import {
	clearUnsavedTimeFormatPreference,
	getTimeFormatPreference,
	setTimeFormatPreference,
	TIME_FORMAT_STORAGE_KEY,
} from "./time-format-store";

// Fired on `window` when the preference changes in this tab. The `storage`
// event only fires in other tabs.
const TIME_FORMAT_CHANGE_EVENT = "prefect-time-format-change";

function subscribe(onChange: () => void): () => void {
	const onStorage = (event: StorageEvent) => {
		// `key` is null when another tab clears localStorage.
		if (event.key === TIME_FORMAT_STORAGE_KEY || event.key === null) {
			clearUnsavedTimeFormatPreference();
			onChange();
		}
	};

	window.addEventListener("storage", onStorage);
	window.addEventListener(TIME_FORMAT_CHANGE_EVENT, onChange);

	return () => {
		window.removeEventListener("storage", onStorage);
		window.removeEventListener(TIME_FORMAT_CHANGE_EVENT, onChange);
	};
}

const getServerSnapshot = (): TimeFormat => "12h";

/**
 * The user's preferred clock for displaying times ("12h" or "24h"),
 * persisted in local storage. Pass it to the date formatting utilities.
 * Every component using this hook updates when the preference changes, in
 * this tab or another one.
 */
export function useTimeFormat() {
	const timeFormat = useSyncExternalStore(
		subscribe,
		getTimeFormatPreference,
		getServerSnapshot,
	);

	const setTimeFormat = useCallback(
		(value: TimeFormat | ((previous: TimeFormat) => TimeFormat)) => {
			const next =
				typeof value === "function" ? value(getTimeFormatPreference()) : value;
			setTimeFormatPreference(next);
			window.dispatchEvent(new Event(TIME_FORMAT_CHANGE_EVENT));
		},
		[],
	);

	return { timeFormat, setTimeFormat, timeFormats: TIME_FORMATS };
}
