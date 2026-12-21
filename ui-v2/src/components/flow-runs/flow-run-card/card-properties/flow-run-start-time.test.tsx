import { act, render, screen } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeFlowRun } from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { FlowRunStartTime } from "./flow-run-start-time";

// Simulates the preference being saved in another tab.
const changeTimeFormat = (timeFormat: TimeFormat) => {
	act(() => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
		window.dispatchEvent(
			new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
		);
	});
};

describe("FlowRunStartTime", () => {
	it("shows lateness for a run that is hours late", () => {
		const flowRun = createFakeFlowRun({
			start_time: null,
			expected_start_time: "2024-01-01T00:00:00.000Z",
			estimated_start_time_delta: 7200,
		});

		render(<FlowRunStartTime flowRun={flowRun} />);

		expect(screen.getByText(/\(2h 0m late\)/)).toBeVisible();
	});

	it("shows lateness in minutes and seconds", () => {
		const flowRun = createFakeFlowRun({
			start_time: null,
			expected_start_time: "2024-01-01T00:00:00.000Z",
			estimated_start_time_delta: 125,
		});

		render(<FlowRunStartTime flowRun={flowRun} />);

		expect(screen.getByText(/\(2m 5s late\)/)).toBeVisible();
	});

	it("omits lateness when the delta is a minute or less", () => {
		const flowRun = createFakeFlowRun({
			start_time: null,
			expected_start_time: "2024-01-01T00:00:00.000Z",
			estimated_start_time_delta: 60,
		});

		render(<FlowRunStartTime flowRun={flowRun} />);

		expect(screen.queryByText(/late/)).not.toBeInTheDocument();
	});

	describe("time format", () => {
		let restoreLocalStorage: () => void;

		beforeEach(() => {
			restoreLocalStorage = mockInMemoryLocalStorage();
		});

		afterEach(() => {
			restoreLocalStorage();
		});

		it("updates the start time when the time format changes", () => {
			const flowRun = createFakeFlowRun({
				start_time: new Date(2024, 0, 1, 13, 30, 0).toISOString(),
				estimated_start_time_delta: 0,
			});

			render(<FlowRunStartTime flowRun={flowRun} />);

			expect(screen.getByText("2024/01/01 01:30:00 PM")).toBeVisible();

			changeTimeFormat("24h");

			expect(screen.getByText("2024/01/01 13:30:00")).toBeVisible();
			expect(screen.queryByText(/PM/)).not.toBeInTheDocument();

			changeTimeFormat("12h");

			expect(screen.getByText("2024/01/01 01:30:00 PM")).toBeVisible();
		});
	});
});
