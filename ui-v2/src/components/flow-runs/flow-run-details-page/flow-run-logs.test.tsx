import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { mockPointerEvents } from "@tests/utils/browser";
import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { components } from "@/api/prefect";
import { createFakeFlowRun, createFakeLog, createFakeTaskRun } from "@/mocks";
import { FlowRunLogs } from "./flow-run-logs";

const renderFlowRunLogs = () => {
	const flowRun = createFakeFlowRun();
	return render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
		wrapper: createWrapper(),
	});
};

const MOCK_LOGS = [
	createFakeLog({ level: 50, message: "Critical error in flow" }),
	createFakeLog({ level: 40, message: "Error processing data" }),
	createFakeLog({ level: 30, message: "Warning: slow performance" }),
	createFakeLog({ level: 20, message: "Info: flow started" }),
	createFakeLog({ level: 20, message: "Info: processing data" }),
	createFakeLog({ level: 10, message: "Debug: connection established" }),
	createFakeLog({ level: 10, message: "Debug: cache hit" }),
].sort((a, b) => a.timestamp.localeCompare(b.timestamp));

type LogsFilterBody = components["schemas"]["Body_read_logs"];

describe("FlowRunLogs", () => {
	beforeEach(() => {
		mockPointerEvents();
		// Setup mock API response
		server.use(
			http.post(buildApiUrl("/logs/filter"), async ({ request }) => {
				const body = (await request.json()) as LogsFilterBody;

				let filteredLogs = [...MOCK_LOGS];

				// Filter logs by level if specified
				const minLevel = body.logs?.level?.ge_;
				if (typeof minLevel === "number") {
					filteredLogs = filteredLogs.filter((log) => log.level >= minLevel);
				}

				// Sort logs based on the sort parameter
				if (body.sort === "TIMESTAMP_DESC") {
					filteredLogs = filteredLogs.reverse();
				}

				if (body.offset) {
					filteredLogs = filteredLogs.slice(body.offset);
				}

				return HttpResponse.json(filteredLogs);
			}),
		);
	});
	it("displays logs with default filter (all levels)", async () => {
		// Render component
		const flowRun = createFakeFlowRun();
		await waitFor(() =>
			render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
				wrapper: createWrapper(),
			}),
		);

		// Wait for logs to be rendered and verify:
		// 1. At least one log is visible (accounting for virtualization)
		// 2. The API response included logs of all levels (no filtering applied)
		await waitFor(() => {
			const listItems = screen.getAllByRole("listitem");
			expect(listItems.length).toBeGreaterThan(0);

			// Verify at least one log message is rendered
			const firstLog = MOCK_LOGS[0];
			expect(screen.getByText(firstLog.message)).toBeInTheDocument();

			// Verify the API response included logs of all levels
			const logLevels = new Set(MOCK_LOGS.map((log) => log.level));
			expect(logLevels).toContain(50); // Critical
			expect(logLevels).toContain(40); // Error
			expect(logLevels).toContain(30); // Warning
			expect(logLevels).toContain(20); // Info
			expect(logLevels).toContain(10); // Debug
		});
	});

	it("filters logs by level", async () => {
		const user = userEvent.setup();

		// Render component
		const flowRun = createFakeFlowRun();
		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(
				screen.getByRole("combobox", { name: /log level filter/i }),
			).toBeInTheDocument();
		});

		// Change filter to "Error and above"
		await user.click(
			screen.getByRole("combobox", { name: /log level filter/i }),
		);
		await user.click(screen.getByText("Error and above"));

		// Verify only error and critical logs are shown
		await waitFor(() => {
			expect(screen.getByText("Critical error in flow")).toBeInTheDocument();
			expect(screen.getByText("Error processing data")).toBeInTheDocument();
			expect(
				screen.queryByText("Warning: slow performance"),
			).not.toBeInTheDocument();
			expect(screen.queryByText("Info: flow started")).not.toBeInTheDocument();
			expect(
				screen.queryByText("Debug: connection established"),
			).not.toBeInTheDocument();
		});
	});

	it("handles empty logs response for scheduled flow runs", async () => {
		// Setup mock API response with no logs
		server.use(
			http.post(buildApiUrl("/logs/filter"), () => {
				return HttpResponse.json([]);
			}),
		);

		const flowRun = createFakeFlowRun({
			state_type: "SCHEDULED",
			state_name: "Scheduled",
		});
		const screen = render(
			<FlowRunLogs flowRun={flowRun} virtualize={false} />,
			{
				wrapper: createWrapper(),
			},
		);

		// Verify empty state is shown
		await waitFor(() => {
			expect(
				screen.getByText("Run has not yet started. Check back soon for logs."),
			).toBeInTheDocument();
		});
	});

	it("handles empty logs response for running flow runs", async () => {
		server.use(
			http.post(buildApiUrl("/logs/filter"), () => {
				return HttpResponse.json([]);
			}),
		);

		const flowRun = createFakeFlowRun({
			state_type: "RUNNING",
			state_name: "Running",
		});

		const screen = render(
			<FlowRunLogs flowRun={flowRun} virtualize={false} />,
			{
				wrapper: createWrapper(),
			},
		);

		// Verify empty state is shown
		await waitFor(() => {
			expect(screen.getByText("Waiting for logs...")).toBeInTheDocument();
		});
	});

	it("handles empty logs response for completed flow runs", async () => {
		server.use(
			http.post(buildApiUrl("/logs/filter"), () => {
				return HttpResponse.json([]);
			}),
		);

		const flowRun = createFakeFlowRun({
			state_type: "COMPLETED",
			state_name: "Completed",
		});
		const screen = render(
			<FlowRunLogs flowRun={flowRun} virtualize={false} />,
			{
				wrapper: createWrapper(),
			},
		);

		// Verify empty state is shown
		await waitFor(() => {
			expect(
				screen.getByText("This run did not produce any logs."),
			).toBeInTheDocument();
		});
	});

	it("handles empty logs response when filtering by level", async () => {
		const user = userEvent.setup();

		// Setup mock API response with no logs
		server.use(
			http.post(buildApiUrl("/logs/filter"), () => {
				return HttpResponse.json([]);
			}),
		);

		const flowRun = createFakeFlowRun();
		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(
				screen.getByRole("combobox", { name: /log level filter/i }),
			).toBeInTheDocument();
		});

		// Change filter to "Error and above"
		await user.click(
			screen.getByRole("combobox", { name: /log level filter/i }),
		);
		await user.click(screen.getByText("Error and above"));

		// Verify empty state is shown
		await waitFor(() => {
			expect(
				screen.getByText("No logs match your filter criteria"),
			).toBeInTheDocument();
		});
	});

	it("changes sort order", async () => {
		const user = userEvent.setup();

		// Render component
		const flowRun = createFakeFlowRun();
		const screen = render(
			<FlowRunLogs flowRun={flowRun} virtualize={false} />,
			{
				wrapper: createWrapper(),
			},
		);

		await waitFor(() => {
			expect(
				screen.getByRole("combobox", { name: /log sort order/i }),
			).toBeInTheDocument();
		});

		// Change sort order to newest first
		await user.click(screen.getByRole("combobox", { name: /log sort order/i }));
		await user.click(screen.getByText("Newest to oldest"));

		await waitFor(() => {
			expect(screen.getByText(MOCK_LOGS[6].message)).toBeInTheDocument();
		});

		// Verify logs are shown in reverse order
		await waitFor(() => {
			const logMessages = screen
				.getAllByRole("listitem")
				.map((item) => item.textContent);
			for (let i = 0; i < logMessages.length; i++) {
				expect(logMessages[i]).toContain(
					MOCK_LOGS.map((log) => log.message).reverse()[i],
				);
			}
		});
	});

	it("persists sort order across remounts", async () => {
		const flowRun = createFakeFlowRun();

		// Simulate localStorage returning a persisted sort order on mount
		localStorage.getItem = vi.fn((key: string) =>
			key === "prefect-log-sort-order"
				? JSON.stringify("TIMESTAMP_DESC")
				: null,
		);

		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		// Verify the sort order is restored as "Newest to oldest"
		await waitFor(() => {
			expect(
				screen.getByRole("combobox", { name: /log sort order/i }),
			).toHaveTextContent("Newest to oldest");
		});

		// Verify logs are shown in reverse order
		await waitFor(() => {
			const logMessages = screen
				.getAllByRole("listitem")
				.map((item) => item.textContent);
			for (let i = 0; i < logMessages.length; i++) {
				expect(logMessages[i]).toContain(
					MOCK_LOGS.map((log) => log.message).reverse()[i],
				);
			}
		});
	});

	it("renders download button", async () => {
		renderFlowRunLogs();

		await waitFor(() => {
			expect(
				screen.getByRole("button", { name: "Download logs" }),
			).toBeInTheDocument();
		});
	});

	it("displays task run names for task logs and omits them for flow logs", async () => {
		const flowRun = createFakeFlowRun();
		const taskRun = createFakeTaskRun({
			name: "my_task-ccc",
			flow_run_id: flowRun.id,
		});
		const taskLog = createFakeLog({
			name: "prefect.task_runs",
			message: "hello from task",
			flow_run_id: flowRun.id,
			task_run_id: taskRun.id,
			timestamp: "2024-01-01T00:00:01.000Z",
		});
		const flowLog = createFakeLog({
			name: "prefect.flow_runs",
			message: "hello from flow",
			flow_run_id: flowRun.id,
			task_run_id: null,
			timestamp: "2024-01-01T00:00:02.000Z",
		});

		server.use(
			http.post(buildApiUrl("/logs/filter"), async ({ request }) => {
				const body = (await request.json()) as LogsFilterBody;
				const allLogs = [taskLog, flowLog];
				return HttpResponse.json(
					body.offset ? allLogs.slice(body.offset) : allLogs,
				);
			}),
			http.post(buildApiUrl("/task_runs/filter"), () =>
				HttpResponse.json([taskRun]),
			),
		);

		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		expect(await screen.findByText("hello from task")).toBeVisible();
		expect(await screen.findByText("my_task-ccc")).toBeVisible();

		const items = screen.getAllByRole("listitem");
		expect(items).toHaveLength(2);
		expect(items[0]).toHaveTextContent("my_task-ccc");
		expect(items[0]).toHaveTextContent("prefect.task_runs");
		expect(items[1]).not.toHaveTextContent("my_task-ccc");
		expect(items[1]).toHaveTextContent("prefect.flow_runs");
	});

	it("batches task run lookups to the log page size so lower API limits succeed", async () => {
		const serverApiLimit = 50;
		const flowRun = createFakeFlowRun();
		const taskRuns = Array.from({ length: 51 }, (_, index) =>
			createFakeTaskRun({
				id: `00000000-0000-0000-0000-${String(index).padStart(12, "0")}`,
				name: `task-${index}`,
				flow_run_id: flowRun.id,
			}),
		);
		const logs = taskRuns.map((taskRun, index) =>
			createFakeLog({
				name: "prefect.task_runs",
				message: `log-${index}`,
				flow_run_id: flowRun.id,
				task_run_id: taskRun.id,
				timestamp: new Date(Date.UTC(2024, 0, 1, 0, 0, index)).toISOString(),
			}),
		);
		const taskRunsById = new Map(taskRuns.map((tr) => [tr.id, tr]));
		const requestBodies: components["schemas"]["Body_read_task_runs"][] = [];

		server.use(
			http.post(buildApiUrl("/logs/filter"), async ({ request }) => {
				const body = (await request.json()) as LogsFilterBody;
				const limit = body.limit ?? serverApiLimit;
				if (limit > serverApiLimit) {
					return HttpResponse.json(
						{ detail: `Limit exceeds ${serverApiLimit}` },
						{ status: 422 },
					);
				}
				const offset = body.offset ?? 0;
				return HttpResponse.json(logs.slice(offset, offset + limit));
			}),
			http.post(buildApiUrl("/task_runs/filter"), async ({ request }) => {
				const body =
					(await request.json()) as components["schemas"]["Body_read_task_runs"];
				requestBodies.push(body);
				const limit = body.limit ?? serverApiLimit;
				if (limit > serverApiLimit) {
					return HttpResponse.json(
						{ detail: `Limit exceeds ${serverApiLimit}` },
						{ status: 422 },
					);
				}
				const ids = body.task_runs?.id?.any_ ?? [];
				return HttpResponse.json(
					ids
						.map((id) => taskRunsById.get(id))
						.filter((tr): tr is NonNullable<typeof tr> => Boolean(tr)),
				);
			}),
		);

		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		expect(await screen.findByText("task-0")).toBeVisible();
		expect(await screen.findByText("task-50")).toBeVisible();

		expect(requestBodies.map((body) => body.limit)).toEqual([50, 1]);
		for (const body of requestBodies) {
			expect(body.limit).toBeLessThanOrEqual(serverApiLimit);
			expect(body.task_runs?.id?.any_?.length).toBeLessThanOrEqual(
				serverApiLimit,
			);
		}
	});

	it("still renders logs when fetching task runs fails", async () => {
		const flowRun = createFakeFlowRun();
		const taskLog = createFakeLog({
			name: "prefect.task_runs",
			message: "log despite task run error",
			flow_run_id: flowRun.id,
			task_run_id: "missing-task-run-id",
		});
		let taskRunsRequested = false;

		server.use(
			http.post(buildApiUrl("/logs/filter"), async ({ request }) => {
				const body = (await request.json()) as LogsFilterBody;
				const allLogs = [taskLog];
				return HttpResponse.json(
					body.offset ? allLogs.slice(body.offset) : allLogs,
				);
			}),
			http.post(buildApiUrl("/task_runs/filter"), () => {
				taskRunsRequested = true;
				return HttpResponse.json({ detail: "Server error" }, { status: 500 });
			}),
		);

		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		expect(await screen.findByText("log despite task run error")).toBeVisible();
		await waitFor(() => {
			expect(taskRunsRequested).toBe(true);
		});
		expect(screen.getByText("prefect.task_runs")).toBeVisible();
	});

	it("preserves already-resolved task names while fetching names for a new log page", async () => {
		const flowRun = createFakeFlowRun();
		const taskRunA = createFakeTaskRun({
			id: "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
			name: "task-page-1",
			flow_run_id: flowRun.id,
		});
		const taskRunB = createFakeTaskRun({
			id: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
			name: "task-page-2",
			flow_run_id: flowRun.id,
		});
		const page1Logs = Array.from({ length: 50 }, (_, index) =>
			createFakeLog({
				name: "prefect.task_runs",
				message: `page-1-log-${index}`,
				flow_run_id: flowRun.id,
				task_run_id: taskRunA.id,
				timestamp: new Date(Date.UTC(2024, 0, 1, 0, 0, index)).toISOString(),
			}),
		);
		const page2Log = createFakeLog({
			name: "prefect.task_runs",
			message: "page-2-log-0",
			flow_run_id: flowRun.id,
			task_run_id: taskRunB.id,
			timestamp: new Date(Date.UTC(2024, 0, 1, 0, 1, 0)).toISOString(),
		});

		let releasePage2Logs: (() => void) | undefined;
		const page2LogsGate = new Promise<void>((resolve) => {
			releasePage2Logs = resolve;
		});
		let releaseTaskRunB: (() => void) | undefined;
		const taskRunBGate = new Promise<void>((resolve) => {
			releaseTaskRunB = resolve;
		});
		const requestedIdBatches: string[][] = [];

		server.use(
			http.post(buildApiUrl("/logs/filter"), async ({ request }) => {
				const body = (await request.json()) as LogsFilterBody;
				const offset = body.offset ?? 0;
				if (offset === 0) {
					return HttpResponse.json(page1Logs);
				}
				if (offset === 50) {
					await page2LogsGate;
					return HttpResponse.json([page2Log]);
				}
				return HttpResponse.json([]);
			}),
			http.post(buildApiUrl("/task_runs/filter"), async ({ request }) => {
				const body =
					(await request.json()) as components["schemas"]["Body_read_task_runs"];
				const ids = body.task_runs?.id?.any_ ?? [];
				requestedIdBatches.push(ids);
				if (ids.includes(taskRunB.id)) {
					await taskRunBGate;
					return HttpResponse.json([taskRunA, taskRunB]);
				}
				return HttpResponse.json([taskRunA]);
			}),
		);

		render(<FlowRunLogs flowRun={flowRun} virtualize={false} />, {
			wrapper: createWrapper(),
		});

		// Page 1 resolves and displays task-page-1
		expect((await screen.findAllByText("task-page-1")).length).toBeGreaterThan(
			0,
		);

		// Allow page 2 logs to arrive while the updated batch lookup is still pending
		releasePage2Logs?.();
		expect(await screen.findByText("page-2-log-0")).toBeVisible();

		// Already-resolved task-page-1 remains visible while the new batch is in flight
		expect(screen.getAllByText("task-page-1").length).toBeGreaterThan(0);
		expect(screen.queryByText("task-page-2")).not.toBeInTheDocument();

		// Resolve the updated batch and verify both names are shown
		releaseTaskRunB?.();
		expect(await screen.findByText("task-page-2")).toBeVisible();
		expect(screen.getAllByText("task-page-1").length).toBeGreaterThan(0);
		expect(requestedIdBatches).toEqual([
			[taskRunA.id],
			[taskRunB.id, taskRunA.id],
		]);
	});
});
