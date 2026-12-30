import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeFlowRun } from "@/mocks";
import { getHourCycleOptions, type TimeFormat } from "@/utils/date";
import { Popover, type PopoverProps } from "./popover";

// Wraps component in test with a Tanstack router provider
const PopoverRouter = (props: PopoverProps) => {
	const rootRoute = createRootRoute({
		component: () => <Popover {...props} />,
	});

	const router = createRouter({
		routeTree: rootRoute,
		history: createMemoryHistory({
			initialEntries: ["/"],
		}),
		context: { queryClient: new QueryClient() },
	});
	return <RouterProvider router={router} />;
};

describe("Flow Run Activity Chart Popover", () => {
	const flowRun = createFakeFlowRun({
		name: "test-flow-run",
		estimated_run_time: 1,
		start_time: "2025-01-01T12:00:00.000Z",
	});

	it("renders popover", async () => {
		render(<PopoverRouter name="test-flow" flowRun={flowRun} />);

		expect(await screen.findByTestId("popover")).toBeInTheDocument();
	});

	it("renders popover with expected content", async () => {
		render(<PopoverRouter name="testFlow" flowRun={flowRun} />);

		expect(await screen.findByText("test-flow-run")).toBeInTheDocument();
		expect(await screen.findByText("1 second")).toBeInTheDocument();
		expect(
			await screen.findByText(
				// The popover uses the default 12-hour clock preference.
				new Date(
					flowRun.start_time ?? flowRun.expected_start_time ?? "",
				).toLocaleString(undefined, getHourCycleOptions("12h")),
			),
		).toBeInTheDocument();
	});
});

describe("Flow Run Activity Chart Popover time format", () => {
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

	it("shows the start time with the selected clock", async () => {
		const flowRun = createFakeFlowRun({
			start_time: new Date(2025, 0, 1, 13, 30).toISOString(),
		});
		render(<PopoverRouter name="test-flow" flowRun={flowRun} />);

		expect(await screen.findByText(/1:30:00\sPM/i)).toBeInTheDocument();

		changeTimeFormat("24h");

		expect(screen.getByText(/13:30:00/)).toBeInTheDocument();
		expect(screen.queryByText(/\d\s?[AP]M\b/i)).not.toBeInTheDocument();
	});
});
