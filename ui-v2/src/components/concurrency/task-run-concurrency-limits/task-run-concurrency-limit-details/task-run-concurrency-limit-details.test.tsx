import { act, render, screen } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { TaskRunConcurrencyLimitDetails } from "./task-run-concurrency-limit-details";

describe("TaskRunConcurrencyLimitDetails", () => {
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

	it("shows the created and updated times with the selected clock", () => {
		render(
			<TaskRunConcurrencyLimitDetails
				data={{
					id: "limit-1",
					tag: "my-tag",
					concurrency_limit: 5,
					active_slots: [],
					created: new Date(2024, 0, 15, 13, 30, 45).toISOString(),
					updated: new Date(2024, 0, 16, 0, 5, 10).toISOString(),
				}}
			/>,
		);

		expect(screen.getByText("2024/01/15 1:30:45 PM")).toBeVisible();
		expect(screen.getByText("2024/01/16 12:05:10 AM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("2024/01/15 13:30:45")).toBeVisible();
		expect(screen.getByText("2024/01/16 00:05:10")).toBeVisible();
	});
});
