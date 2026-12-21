import { act, render } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import type { ComponentProps } from "react";
import type { XAxis } from "recharts";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { EventsLineChart } from "./events-line-chart";

// jsdom has no layout, so Recharts renders empty tick labels. Capture the
// axis tick formatter instead to check the labels it produces.
const xAxis = vi.hoisted(() => ({
	tickFormatter: undefined as ((value: number) => string) | undefined,
}));

vi.mock("recharts", async (importOriginal) => {
	const actual = await importOriginal<typeof import("recharts")>();
	return {
		...actual,
		XAxis: (props: ComponentProps<typeof XAxis>) => {
			xAxis.tickFormatter = props.tickFormatter as (value: number) => string;
			return null;
		},
	};
});

describe("EventsLineChart time format", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
		xAxis.tickFormatter = undefined;
	});

	afterEach(() => {
		restoreLocalStorage();
	});

	// Simulates the preference being saved in another tab.
	const changeTimeFormat = (timeFormat: TimeFormat) => {
		act(() => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
			window.dispatchEvent(
				new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
			);
		});
	};

	it("labels the time axis with the selected clock", () => {
		const tick = new Date(2024, 0, 15, 13, 30).getTime();
		render(<EventsLineChart data={[]} />);

		expect(xAxis.tickFormatter?.(tick)).toBe("01:30 PM");

		changeTimeFormat("24h");

		expect(xAxis.tickFormatter?.(tick)).toBe("13:30");
	});
});
