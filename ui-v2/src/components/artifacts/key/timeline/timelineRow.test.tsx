import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, waitFor } from "@testing-library/react";
import { createWrapper } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { ArtifactWithFlowRunAndTaskRun } from "@/api/artifacts";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import {
	createFakeArtifact,
	createFakeFlowRun,
	createFakeTaskRun,
} from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { TimelineRow, type TimelineRowProps } from "./timelineRow";

// Wraps component in test with a Tanstack router provider
const TimelineCardRouter = (props: TimelineRowProps) => {
	const rootRoute = createRootRoute({
		component: () => <TimelineRow {...props} />,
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

describe("Timeline Container", () => {
	it("renders timeline rows", async () => {
		const artifact: ArtifactWithFlowRunAndTaskRun = createFakeArtifact({
			id: "test-id",
		});

		const flowRun = createFakeFlowRun({
			id: "test-flow-run",
			name: "Test Flow Run",
		});

		const taskRun = createFakeTaskRun({
			id: "test-task-run",
			name: "Test Task Run",
		});

		artifact.flow_run = flowRun;
		artifact.task_run = taskRun;

		const { getByTestId } = await waitFor(() =>
			render(<TimelineCardRouter artifact={artifact} />, {
				wrapper: createWrapper(),
			}),
		);

		expect(getByTestId("timeline-row-test-id")).toBeTruthy();
	});
});

describe("TimelineRow time format", () => {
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

	it("updates the created time when the time format changes", async () => {
		const artifact: ArtifactWithFlowRunAndTaskRun = createFakeArtifact({
			id: "test-id",
			created: new Date(2024, 0, 15, 13, 30).toISOString(),
		});

		const screen = await waitFor(() =>
			render(<TimelineCardRouter artifact={artifact} />, {
				wrapper: createWrapper(),
			}),
		);

		expect(await screen.findByText("01:30 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("13:30")).toBeVisible();
	});
});
