import { act, render } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeLog } from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { RunLogs } from ".";

describe("RunLogs time format", () => {
	// Local midnight, so the expected times hold in any time zone.
	const localMidnight = new Date(2021, 0, 1, 0, 0).toISOString();

	afterEach(() => {
		vi.restoreAllMocks();
	});

	it("displays the log time on a 12-hour clock by default", () => {
		const log = createFakeLog({ timestamp: localMidnight });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("12:00:00 AM")).toBeVisible();
	});

	it("displays the log time on a 24-hour clock when preferred", () => {
		vi.spyOn(localStorage, "getItem").mockReturnValue('"24h"');
		const log = createFakeLog({ timestamp: localMidnight });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("00:00:00")).toBeVisible();
	});
});

describe("RunLogs time format changes", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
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

	it("updates the log time when the time format changes", () => {
		const log = createFakeLog({
			timestamp: new Date(2024, 0, 15, 13, 30).toISOString(),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("1:30:00 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("13:30:00")).toBeVisible();
	});
});
