import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	Outlet,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { createContext, type ReactNode, useContext } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import {
	createFakeFlow,
	createFakeFlowRun,
	createFakeState,
	createFakeTaskRun,
} from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { TaskRunsListItem } from "./task-runs-list-item";

const TestChildrenContext = createContext<ReactNode>(null);

function RenderTestChildren() {
	const children = useContext(TestChildrenContext);
	return (
		<>
			{children}
			<Outlet />
		</>
	);
}

const renderWithProviders = async (ui: ReactNode) => {
	const queryClient = new QueryClient({
		defaultOptions: {
			queries: {
				retry: false,
			},
		},
	});

	const rootRoute = createRootRoute({
		component: RenderTestChildren,
	});

	const router = createRouter({
		routeTree: rootRoute,
		history: createMemoryHistory({ initialEntries: ["/"] }),
	});

	const result = render(
		<QueryClientProvider client={queryClient}>
			<TestChildrenContext.Provider value={ui}>
				<RouterProvider router={router} />
			</TestChildrenContext.Provider>
		</QueryClientProvider>,
	);

	await waitFor(() => {
		expect(router.state.status).toBe("idle");
	});

	return result;
};

describe("TaskRunsListItem", () => {
	describe("basic rendering", () => {
		it("renders task run name as a link", async () => {
			const taskRun = createFakeTaskRun({
				id: "task-run-1",
				name: "my-task-run",
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			const link = screen.getByRole("link", { name: "my-task-run" });
			expect(link).toBeVisible();
			expect(link).toHaveAttribute("href", "/runs/task-run/task-run-1");
		});

		it("renders state badge with correct state", async () => {
			const state = createFakeState({ type: "COMPLETED", name: "Completed" });
			const taskRun = createFakeTaskRun({
				state,
				state_type: state.type,
				state_name: state.name,
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText("Completed")).toBeVisible();
		});

		it("renders tags", async () => {
			const taskRun = createFakeTaskRun({ tags: ["tag1", "tag2"] });
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText("tag1")).toBeVisible();
			expect(screen.getByText("tag2")).toBeVisible();
		});

		it("renders duration when available", async () => {
			const taskRun = createFakeTaskRun({
				total_run_time: 300,
				estimated_run_time: 300,
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText("5 minutes")).toBeVisible();
		});

		it("does not render duration when zero", async () => {
			const taskRun = createFakeTaskRun({
				total_run_time: 0,
				estimated_run_time: 0,
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.queryByText("0 seconds")).not.toBeInTheDocument();
		});

		it("renders start time when available", async () => {
			const taskRun = createFakeTaskRun({
				start_time: "2024-01-01T10:00:00Z",
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText(/2024\/01\/01/)).toBeVisible();
		});

		it("renders expected start time when start_time is not available", async () => {
			const taskRun = createFakeTaskRun({
				start_time: null,
				expected_start_time: "2024-01-01T10:00:00Z",
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText(/2024\/01\/01/)).toBeVisible();
		});

		it("renders 'No start time' when neither start_time nor expected_start_time is available", async () => {
			const taskRun = createFakeTaskRun({
				start_time: null,
				expected_start_time: null,
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByText("No start time")).toBeVisible();
		});
	});

	describe("breadcrumb navigation", () => {
		it("renders flow name in breadcrumbs when flow is provided", async () => {
			const taskRun = createFakeTaskRun({ id: "task-run-1", name: "my-task" });
			const flow = createFakeFlow({ id: "flow-1", name: "my-flow" });
			await renderWithProviders(
				<TaskRunsListItem taskRun={taskRun} flow={flow} />,
			);

			const flowLink = screen.getByRole("link", { name: "my-flow" });
			expect(flowLink).toBeVisible();
			expect(flowLink).toHaveAttribute("href", "/flows/flow/flow-1");
		});

		it("renders flow run name in breadcrumbs when flowRun is provided", async () => {
			const taskRun = createFakeTaskRun({ id: "task-run-1", name: "my-task" });
			const flowRun = createFakeFlowRun({
				id: "flow-run-1",
				name: "my-flow-run",
			});
			await renderWithProviders(
				<TaskRunsListItem taskRun={taskRun} flowRun={flowRun} />,
			);

			const flowRunLink = screen.getByRole("link", { name: "my-flow-run" });
			expect(flowRunLink).toBeVisible();
			expect(flowRunLink).toHaveAttribute("href", "/runs/flow-run/flow-run-1");
		});

		it("renders full breadcrumb path when both flow and flowRun are provided", async () => {
			const taskRun = createFakeTaskRun({
				id: "task-run-1",
				name: "my-task-run",
			});
			const flow = createFakeFlow({ id: "flow-1", name: "my-flow" });
			const flowRun = createFakeFlowRun({
				id: "flow-run-1",
				name: "my-flow-run",
				flow_id: "flow-1",
			});
			await renderWithProviders(
				<TaskRunsListItem taskRun={taskRun} flow={flow} flowRun={flowRun} />,
			);

			expect(screen.getByRole("link", { name: "my-flow" })).toBeVisible();
			expect(screen.getByRole("link", { name: "my-flow-run" })).toBeVisible();
			expect(screen.getByRole("link", { name: "my-task-run" })).toBeVisible();
		});

		it("renders only task run name when no flow or flowRun is provided", async () => {
			const taskRun = createFakeTaskRun({
				id: "task-run-1",
				name: "my-task-run",
			});
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.getByRole("link", { name: "my-task-run" })).toBeVisible();
			expect(
				screen.queryByRole("link", { name: "my-flow" }),
			).not.toBeInTheDocument();
			expect(
				screen.queryByRole("link", { name: "my-flow-run" }),
			).not.toBeInTheDocument();
		});
	});

	describe("checkbox selection", () => {
		it("renders checkbox when onCheckedChange prop is provided", async () => {
			const taskRun = createFakeTaskRun();
			const onCheckedChange = vi.fn();
			await renderWithProviders(
				<TaskRunsListItem
					taskRun={taskRun}
					checked={false}
					onCheckedChange={onCheckedChange}
				/>,
			);

			expect(screen.getByRole("checkbox")).toBeVisible();
		});

		it("does not render checkbox when onCheckedChange prop is not provided", async () => {
			const taskRun = createFakeTaskRun();
			await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

			expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
		});

		it("calls onCheckedChange when checkbox is clicked", async () => {
			const user = userEvent.setup();
			const taskRun = createFakeTaskRun();
			const onCheckedChange = vi.fn();
			await renderWithProviders(
				<TaskRunsListItem
					taskRun={taskRun}
					checked={false}
					onCheckedChange={onCheckedChange}
				/>,
			);

			await user.click(screen.getByRole("checkbox"));
			expect(onCheckedChange).toHaveBeenCalledWith(true);
		});

		it("reflects checked state correctly", async () => {
			const taskRun = createFakeTaskRun();
			const onCheckedChange = vi.fn();
			await renderWithProviders(
				<TaskRunsListItem
					taskRun={taskRun}
					checked={true}
					onCheckedChange={onCheckedChange}
				/>,
			);

			expect(screen.getByRole("checkbox")).toBeChecked();
		});
	});

	describe("state-based styling", () => {
		const stateTypes = [
			{ type: "COMPLETED", borderClass: "border-l-state-completed-600" },
			{ type: "FAILED", borderClass: "border-l-state-failed-600" },
			{ type: "RUNNING", borderClass: "border-l-state-running-600" },
			{ type: "CANCELLED", borderClass: "border-l-state-cancelled-600" },
			{ type: "CANCELLING", borderClass: "border-l-state-cancelling-600" },
			{ type: "CRASHED", borderClass: "border-l-state-crashed-600" },
			{ type: "PAUSED", borderClass: "border-l-state-paused-600" },
			{ type: "PENDING", borderClass: "border-l-state-pending-600" },
			{ type: "SCHEDULED", borderClass: "border-l-state-scheduled-600" },
		] as const;

		stateTypes.forEach(({ type, borderClass }) => {
			it(`applies ${borderClass} border for ${type} state`, async () => {
				const state = createFakeState({ type, name: type });
				const taskRun = createFakeTaskRun({
					state,
					state_type: type,
					state_name: type,
				});
				const { container } = await renderWithProviders(
					<TaskRunsListItem taskRun={taskRun} />,
				);

				const card = container.querySelector('[class*="border-l-"]');
				expect(card).toHaveClass(borderClass);
			});
		});
	});
});

describe("TaskRunsListItem time format", () => {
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

	it("updates the start time when the time format changes", async () => {
		const taskRun = createFakeTaskRun({
			start_time: new Date(2024, 0, 15, 13, 30).toISOString(),
		});
		await renderWithProviders(<TaskRunsListItem taskRun={taskRun} />);

		expect(screen.getByText("2024/01/15 01:30:00 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("2024/01/15 13:30:00")).toBeVisible();
	});
});
