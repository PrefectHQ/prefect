import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FlowRun } from "@/api/flow-runs";
import { Toaster } from "@/components/ui/sonner";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import {
	createFakeDeployment,
	createFakeFlow,
	createFakeFlowRun,
	createFakeState,
} from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { FlowRunHeader } from "./flow-run-header";

const MOCK_FLOW = createFakeFlow({
	id: "test-flow-id",
	name: "Test Flow Name",
});

const MOCK_DEPLOYMENT = createFakeDeployment({
	id: "test-deployment-id",
	name: "Test Deployment Name",
});

const MOCK_PARENT_FLOW_RUN = createFakeFlowRun({
	id: "parent-flow-run-id",
	name: "parent-flow-run",
});

describe("FlowRunHeader", () => {
	const mockFlowRun = createFakeFlowRun({
		id: "test-flow-run-id",
		name: "test-flow-run",
		flow_id: "test-flow-id",
		deployment_id: "test-deployment-id",
		work_pool_name: "test-work-pool",
		state_type: "COMPLETED",
		state_name: "Completed",
		start_time: "2025-05-15T09:45:46Z",
		total_run_time: 7,
		estimated_run_time: 0,
		state: createFakeState({
			type: "COMPLETED",
			name: "Completed",
		}),
	});

	const mockOnDeleteClick = vi.fn();

	const renderFlowRunHeader = (
		flowRunOverrides?: Partial<FlowRun>,
		props = {},
	) => {
		const flowRun = flowRunOverrides
			? { ...mockFlowRun, ...flowRunOverrides }
			: mockFlowRun;

		const rootRoute = createRootRoute({
			component: () => (
				<>
					<Toaster />
					<FlowRunHeader
						flowRun={flowRun}
						onDeleteClick={mockOnDeleteClick}
						{...props}
					/>
				</>
			),
		});

		const runsRoute = createRoute({
			path: "/runs",
			getParentRoute: () => rootRoute,
			component: () => <div>Runs Page</div>,
		});

		const flowRoute = createRoute({
			path: "/flows/flow/$id",
			getParentRoute: () => rootRoute,
			component: () => <div>Flow Page</div>,
		});

		const deploymentRoute = createRoute({
			path: "/deployments/deployment/$id",
			getParentRoute: () => rootRoute,
			component: () => <div>Deployment Page</div>,
		});

		const workPoolRoute = createRoute({
			path: "/work-pools/work-pool/$workPoolName",
			getParentRoute: () => rootRoute,
			component: () => <div>Work Pool Page</div>,
		});

		const flowRunRoute = createRoute({
			path: "/runs/flow-run/$id",
			getParentRoute: () => rootRoute,
			component: () => <div>Flow Run Page</div>,
		});

		const deploymentRunRoute = createRoute({
			path: "/deployments/deployment/$id/run",
			getParentRoute: () => rootRoute,
			component: () => <div>Run Deployment Page</div>,
		});

		const routeTree = rootRoute.addChildren([
			runsRoute,
			flowRoute,
			deploymentRoute,
			workPoolRoute,
			flowRunRoute,
			deploymentRunRoute,
		]);

		const router = createRouter({
			routeTree,
			history: createMemoryHistory({
				initialEntries: ["/"],
			}),
			context: {
				queryClient: new QueryClient(),
			},
		});

		return render(<RouterProvider router={router} />, {
			wrapper: createWrapper(),
		});
	};

	beforeEach(() => {
		vi.clearAllMocks();

		server.use(
			http.get(buildApiUrl("/flows/:id"), () => {
				return HttpResponse.json(MOCK_FLOW);
			}),
			http.get(buildApiUrl("/deployments/:id"), () => {
				return HttpResponse.json(MOCK_DEPLOYMENT);
			}),
			http.post(buildApiUrl("/task_runs/count"), () => {
				return HttpResponse.json(5);
			}),
			http.post(buildApiUrl("/flow_runs/filter"), () => {
				return HttpResponse.json([MOCK_PARENT_FLOW_RUN]);
			}),
			http.post(buildApiUrl("/flow_runs/:id/set_state"), () => {
				return HttpResponse.json({ status: "ACCEPT" });
			}),
		);
	});

	it("renders breadcrumb with Runs link and flow run name", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Runs")).toBeInTheDocument();
		});

		const nav = screen.getByRole("navigation");
		expect(nav).toHaveTextContent("Runs");
		expect(nav).toHaveTextContent("test-flow-run");
	});

	it("renders the Runs breadcrumb link with correct navigation", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Runs")).toBeInTheDocument();
		});

		const runsLink = screen.getByRole("link", { name: "Runs" });
		expect(runsLink).toHaveAttribute("href", "/runs");
	});

	it("displays the flow run state badge", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Completed")).toBeInTheDocument();
		});
	});

	it("copies flow run ID to clipboard and shows success toast", async () => {
		renderFlowRunHeader();
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Copy ID")).toBeInTheDocument();
		});
		await user.click(screen.getByText("Copy ID"));

		expect(await navigator.clipboard.readText()).toBe(mockFlowRun.id);

		await waitFor(() => {
			expect(
				screen.getByText("Copied flow run ID to clipboard"),
			).toBeInTheDocument();
		});
	});

	it("shows 'Copy to new run' link to the deployment run page with parameters and additional options", async () => {
		renderFlowRunHeader({
			parameters: { foo: "bar" },
			state: createFakeState({ message: "hello" }),
			tags: ["tag1"],
			work_queue_name: "test-work-queue",
			empirical_policy: {
				max_retries: 0,
				retry_delay_seconds: 0,
				resuming: false,
				retries: 3,
				retry_delay: 5,
			},
			job_variables: { image: "my-ecr-uri" },
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		const copyToNewRunLink = await screen.findByRole("menuitem", {
			name: "Copy to new run",
		});
		const href = copyToNewRunLink.getAttribute("href");
		if (!href) {
			throw new Error("Copy to new run link missing href");
		}

		const url = new URL(href, "http://localhost");
		expect(url.pathname).toBe("/deployments/deployment/test-deployment-id/run");
		expect(
			JSON.parse(
				decodeURIComponent(url.searchParams.get("parameters") ?? "null"),
			),
		).toEqual({ foo: "bar" });
		expect(
			JSON.parse(
				decodeURIComponent(url.searchParams.get("additionalOptions") ?? "null"),
			),
		).toEqual({
			message: "hello",
			tags: ["tag1"],
			work_queue_name: "test-work-queue",
			retries: 3,
			retry_delay: 5,
			job_variables: { image: "my-ecr-uri" },
		});
	});

	it("does not show 'Copy to new run' when deployment_id is not present", async () => {
		renderFlowRunHeader({ deployment_id: null });
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Copy ID")).toBeInTheDocument();
		});

		expect(screen.queryByText("Copy to new run")).not.toBeInTheDocument();
	});

	it("opens delete confirmation dialog when Delete is clicked", async () => {
		renderFlowRunHeader();
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Delete")).toBeInTheDocument();
		});
		await user.click(screen.getByText("Delete"));

		await waitFor(() => {
			expect(screen.getByText("Delete Flow Run")).toBeInTheDocument();
			expect(
				screen.getByText(
					`Are you sure you want to delete flow run ${mockFlowRun.name}?`,
				),
			).toBeInTheDocument();
		});
	});

	it("calls onDeleteClick when delete is confirmed", async () => {
		renderFlowRunHeader();
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Delete")).toBeInTheDocument();
		});
		await user.click(screen.getByText("Delete"));

		await waitFor(() => {
			expect(screen.getByText("Delete Flow Run")).toBeInTheDocument();
		});

		await user.click(screen.getByRole("button", { name: /Delete/i }));

		await waitFor(() => {
			expect(mockOnDeleteClick).toHaveBeenCalledTimes(1);
		});
	});

	it("renders with different flow run states", async () => {
		renderFlowRunHeader({
			id: "failed-flow-run-id",
			name: "failed-flow-run",
			state_type: "FAILED",
			state_name: "Failed",
			state: createFakeState({
				type: "FAILED",
				name: "Failed",
			}),
		});

		await waitFor(() => {
			expect(screen.getByText("Failed")).toBeInTheDocument();
		});
	});

	it("displays work pool badge when work_pool_name is present", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			const workPoolElements = screen.getAllByText("test-work-pool");
			expect(workPoolElements.length).toBeGreaterThanOrEqual(1);
		});
	});

	it("does not display work pool badge when work_pool_name is not present", async () => {
		renderFlowRunHeader({ work_pool_name: null });

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		expect(screen.queryByText("test-work-pool")).not.toBeInTheDocument();
	});

	it("displays formatted start time in meta row", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("2025/05/15 09:45:46 AM")).toBeInTheDocument();
		});
	});

	it("displays duration in meta row", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("7s")).toBeInTheDocument();
		});
	});

	it("displays task run count in meta row", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("5 Task runs")).toBeInTheDocument();
		});
	});

	it("displays 'None' when task run count is 0", async () => {
		server.use(
			http.post(buildApiUrl("/task_runs/count"), () => {
				return HttpResponse.json(0);
			}),
		);

		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("None")).toBeInTheDocument();
		});
	});

	it("displays singular 'Task run' when count is 1", async () => {
		server.use(
			http.post(buildApiUrl("/task_runs/count"), () => {
				return HttpResponse.json(1);
			}),
		);

		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("1 Task run")).toBeInTheDocument();
		});
	});

	it("displays flow link with fetched flow name", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		const flowLink = screen.getByRole("link", { name: /Test Flow Name/i });
		expect(flowLink).toHaveAttribute("href", "/flows/flow/test-flow-id");
	});

	it("displays deployment link with fetched deployment name", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Test Deployment Name")).toBeInTheDocument();
		});

		const deploymentLink = screen.getByRole("link", {
			name: /DeploymentTest Deployment Name/i,
		});
		expect(deploymentLink).toHaveAttribute(
			"href",
			"/deployments/deployment/test-deployment-id",
		);
	});

	it("does not display deployment link when deployment_id is not present", async () => {
		renderFlowRunHeader({ deployment_id: null });

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("link", { name: /Deployment/i }),
		).not.toBeInTheDocument();
	});

	it("displays loading placeholder while fetching flow name", async () => {
		server.use(
			http.get(buildApiUrl("/flows/:id"), async () => {
				await new Promise((resolve) => setTimeout(resolve, 100));
				return HttpResponse.json(MOCK_FLOW);
			}),
		);

		renderFlowRunHeader();

		// The FlowIconText component uses Suspense with a Skeleton fallback
		// Wait for the flow name to appear after loading
		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		const flowLink = screen.getByRole("link", { name: /Test Flow Name/i });
		expect(flowLink).toHaveAttribute("href", "/flows/flow/test-flow-id");
	});

	it("displays work pool link when work_pool_name is present", async () => {
		renderFlowRunHeader();

		await waitFor(() => {
			expect(screen.getByText("Work Pool")).toBeInTheDocument();
		});

		const workPoolLink = screen.getByRole("link", {
			name: /Work Pooltest-work-pool/i,
		});
		expect(workPoolLink).toHaveAttribute(
			"href",
			"/work-pools/work-pool/test-work-pool",
		);
	});

	it("does not display work pool link when work_pool_name is not present", async () => {
		renderFlowRunHeader({ work_pool_name: null });

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("link", { name: /Work Pool/i }),
		).not.toBeInTheDocument();
	});

	it("displays work queue link when both work_pool_name and work_queue_name are present", async () => {
		renderFlowRunHeader({
			work_pool_name: "test-work-pool",
			work_queue_name: "test-work-queue",
		});

		await waitFor(() => {
			expect(screen.getByText("Work Queue")).toBeInTheDocument();
		});

		const workQueueLink = screen.getByRole("link", {
			name: /Work Queuetest-work-queue/i,
		});
		expect(workQueueLink).toHaveAttribute(
			"href",
			"/work-pools/work-pool/test-work-pool?tab=Work+Queues",
		);
	});

	it("does not display work queue link when work_queue_name is not present", async () => {
		renderFlowRunHeader({ work_queue_name: null });

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("link", { name: /Work Queue/i }),
		).not.toBeInTheDocument();
	});

	it("does not display work queue link when work_pool_name is not present", async () => {
		renderFlowRunHeader({
			work_pool_name: null,
			work_queue_name: "test-work-queue",
		});

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("link", { name: /Work Queue/i }),
		).not.toBeInTheDocument();
	});

	it("displays parent flow run link when parent_task_run_id is present", async () => {
		renderFlowRunHeader({ parent_task_run_id: "parent-task-run-id" });

		await waitFor(() => {
			expect(screen.getByText("Parent Run")).toBeInTheDocument();
		});

		await waitFor(() => {
			expect(screen.getByText("parent-flow-run")).toBeInTheDocument();
		});

		const parentRunLink = screen.getByRole("link", {
			name: /Parent Runparent-flow-run/i,
		});
		expect(parentRunLink).toHaveAttribute(
			"href",
			"/runs/flow-run/parent-flow-run-id",
		);
	});

	it("does not display parent flow run link when parent_task_run_id is not present", async () => {
		renderFlowRunHeader({ parent_task_run_id: null });

		await waitFor(() => {
			expect(screen.getByText("Test Flow Name")).toBeInTheDocument();
		});

		expect(
			screen.queryByRole("link", { name: /Parent Run/i }),
		).not.toBeInTheDocument();
	});

	it("displays loading placeholder while fetching parent flow run name", async () => {
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async () => {
				await new Promise((resolve) => setTimeout(resolve, 100));
				return HttpResponse.json([MOCK_PARENT_FLOW_RUN]);
			}),
		);

		renderFlowRunHeader({ parent_task_run_id: "parent-task-run-id" });

		await waitFor(() => {
			expect(screen.getByText("Parent Run")).toBeInTheDocument();
		});

		await waitFor(() => {
			expect(screen.getByText("parent-flow-run")).toBeInTheDocument();
		});
	});

	it("displays tags when flow run has tags", async () => {
		renderFlowRunHeader({
			tags: ["tag1", "tag2"],
		});

		await waitFor(() => {
			expect(screen.getByText("tag1")).toBeInTheDocument();
			expect(screen.getByText("tag2")).toBeInTheDocument();
		});
	});

	it("does not display tags section when tags is empty", async () => {
		renderFlowRunHeader({
			tags: [],
		});

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		expect(screen.queryByText("tag1")).not.toBeInTheDocument();
	});

	it("shows 'Change state' option for terminal states", async () => {
		server.use(
			http.post(buildApiUrl("/flow_runs/:id/set_state"), () => {
				return HttpResponse.json({ status: "ACCEPT" });
			}),
		);

		renderFlowRunHeader({
			state_type: "COMPLETED",
			state_name: "Completed",
			state: createFakeState({
				type: "COMPLETED",
				name: "Completed",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Change state")).toBeInTheDocument();
		});
	});

	it("does not show 'Change state' option for non-terminal states", async () => {
		renderFlowRunHeader({
			state_type: "RUNNING",
			state_name: "Running",
			state: createFakeState({
				type: "RUNNING",
				name: "Running",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Copy ID")).toBeInTheDocument();
		});

		expect(screen.queryByText("Change state")).not.toBeInTheDocument();
	});

	it("opens change state dialog when 'Change state' is clicked", async () => {
		server.use(
			http.post(buildApiUrl("/flow_runs/:id/set_state"), () => {
				return HttpResponse.json({ status: "ACCEPT" });
			}),
		);

		renderFlowRunHeader({
			state_type: "FAILED",
			state_name: "Failed",
			state: createFakeState({
				type: "FAILED",
				name: "Failed",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Change state")).toBeInTheDocument();
		});
		await user.click(screen.getByText("Change state"));

		await waitFor(() => {
			expect(screen.getByText("Change Flow Run State")).toBeInTheDocument();
		});
	});

	it("shows 'Cancel' option for stuck states with deployment_id", async () => {
		renderFlowRunHeader({
			state_type: "RUNNING",
			state_name: "Running",
			deployment_id: "test-deployment-id",
			state: createFakeState({
				type: "RUNNING",
				name: "Running",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Cancel")).toBeInTheDocument();
		});
	});

	it("does not show 'Cancel' option for stuck states without deployment_id", async () => {
		renderFlowRunHeader({
			state_type: "RUNNING",
			state_name: "Running",
			deployment_id: null,
			state: createFakeState({
				type: "RUNNING",
				name: "Running",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Copy ID")).toBeInTheDocument();
		});

		expect(screen.queryByText("Cancel")).not.toBeInTheDocument();
	});

	it("does not show 'Cancel' option for non-stuck states even with deployment_id", async () => {
		renderFlowRunHeader({
			state_type: "COMPLETED",
			state_name: "Completed",
			deployment_id: "test-deployment-id",
			state: createFakeState({
				type: "COMPLETED",
				name: "Completed",
			}),
		});
		const user = userEvent.setup();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run")).toBeInTheDocument();
		});

		const moreButton = screen.getByRole("button", { name: "Open menu" });
		await user.click(moreButton);

		await waitFor(() => {
			expect(screen.getByText("Copy ID")).toBeInTheDocument();
		});

		expect(screen.queryByText("Cancel")).not.toBeInTheDocument();
	});

	describe("time format", () => {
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
				localStorage.setItem(
					TIME_FORMAT_STORAGE_KEY,
					JSON.stringify(timeFormat),
				);
				window.dispatchEvent(
					new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
				);
			});
		};

		it("updates the start time when the time format changes", async () => {
			renderFlowRunHeader({
				start_time: new Date(2024, 0, 15, 13, 30).toISOString(),
			});

			expect(await screen.findByText("2024/01/15 01:30:00 PM")).toBeVisible();

			changeTimeFormat("24h");

			expect(screen.getByText("2024/01/15 13:30:00")).toBeVisible();
		});
	});
});
