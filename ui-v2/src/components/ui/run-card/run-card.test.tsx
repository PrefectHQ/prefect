import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { components } from "@/api/prefect";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeTaskRun } from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { RunCard } from "./run-card";

const RunCardRouter = ({
	taskRun,
}: {
	taskRun: components["schemas"]["TaskRun"];
}) => {
	const rootRoute = createRootRoute({
		component: () => <RunCard taskRun={taskRun} />,
	});

	const router = createRouter({
		routeTree: rootRoute,
		history: createMemoryHistory({ initialEntries: ["/"] }),
		context: { queryClient: new QueryClient() },
	});

	return <RouterProvider router={router} />;
};

describe("RunCard", () => {
	it("displays the duration in hours and minutes", async () => {
		const taskRun = createFakeTaskRun({
			estimated_run_time: 42787.67,
		});

		render(<RunCardRouter taskRun={taskRun} />);

		await waitFor(() => {
			expect(screen.getByText("11h 53m")).toBeVisible();
		});
	});
});

describe("RunCard time format", () => {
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
		const taskRun = createFakeTaskRun({
			start_time: new Date(2024, 0, 15, 13, 30, 45).toISOString(),
		});
		render(<RunCardRouter taskRun={taskRun} />);

		expect(await screen.findByText("2024/01/15 1:30:45 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("2024/01/15 13:30:45")).toBeVisible();
	});
});
