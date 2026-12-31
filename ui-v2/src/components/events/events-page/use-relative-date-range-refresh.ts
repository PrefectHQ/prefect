import { focusManager } from "@tanstack/react-query";
import { useEffect, useReducer } from "react";
import {
	type EventsSearchParams,
	getDateRangeKind,
} from "@/api/events/filters";

const SPAN_REFRESH_INTERVAL = 60_000;

type UseRelativeDateRangeRefreshOptions = {
	search: EventsSearchParams;
	dateRange: { from: string; to: string };
	enabled: boolean;
};

/**
 * Re-renders when the events date range moves with the clock, so its bounds
 * (and the query keys and request bodies built from them) are recalculated
 * without waiting for a response to change.
 *
 * Spans move every minute while the window is focused, so their queries
 * should not also refetch on an interval. Today moves at local midnight.
 * Fixed ranges never move.
 */
export function useRelativeDateRangeRefresh({
	search,
	dateRange,
	enabled,
}: UseRelativeDateRangeRefreshOptions): void {
	const [, refresh] = useReducer((count: number) => count + 1, 0);
	const kind = getDateRangeKind(search);

	useEffect(() => {
		if (!enabled || kind === "range") return;

		if (kind === "span") {
			const timer = setInterval(() => {
				if (focusManager.isFocused()) refresh();
			}, SPAN_REFRESH_INTERVAL);
			return () => clearInterval(timer);
		}

		const end = new Date(dateRange.to).getTime();
		let timer: ReturnType<typeof setTimeout>;
		const scheduleAfterEnd = () => {
			timer = setTimeout(
				() => (Date.now() > end ? refresh() : scheduleAfterEnd()),
				end + 1 - Date.now(),
			);
		};
		scheduleAfterEnd();
		return () => clearTimeout(timer);
	}, [enabled, kind, dateRange.to]);
}
