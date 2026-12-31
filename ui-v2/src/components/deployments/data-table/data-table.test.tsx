import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import {
	act,
	fireEvent,
	render,
	screen,
	waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import {
	mockInMemoryLocalStorage,
	mockPointerEvents,
} from "@tests/utils/browser";
import { HttpResponse, http } from "msw";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DeploymentWithFlow } from "@/api/deployments";
import { Toaster } from "@/components/ui/sonner";
import {
	createFakeFlowRun,
	createFakeFlowRunWithDeploymentAndFlow,
} from "@/mocks/create-fake-flow-run";
import { DeploymentsDataTable, type DeploymentsDataTableProps } from ".";

describe("DeploymentsDataTable", () => {
	beforeEach(() => {
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async ({ request }) => {
				const { limit } = (await request.json()) as { limit: number };

				return HttpResponse.json(
					Array.from({ length: limit }, createFakeFlowRunWithDeploymentAndFlow),
				);
			}),
			// Tag suggestions for the tags filter
			http.post(buildApiUrl("/deployments/filter"), () =>
				HttpResponse.json([mockDeployment]),
			),
		);
	});
	const mockDeployment: DeploymentWithFlow = {
		id: "test-id",
		created: new Date().toISOString(),
		updated: new Date().toISOString(),
		name: "Test Deployment",
		flow_id: "flow-id",
		paused: false,
		status: "READY",
		enforce_parameter_schema: true,
		tags: ["tag1", "tag2"],
		flow: {
			id: "flow-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			name: "test-flow",
		},
	};

	const defaultProps = {
		deployments: [mockDeployment],
		currentDeploymentsCount: 1,
		pageCount: 5,
		pagination: {
			pageSize: 10,
			pageIndex: 2,
		},
		sort: "NAME_ASC" as const,
		columnFilters: [],
		onPaginationChange: vi.fn(),
		onSortChange: vi.fn(),
		onColumnFiltersChange: vi.fn(),
	};

	// Wraps component in test with a Tanstack router provider
	const DeploymentsDataTableRouter = (props: DeploymentsDataTableProps) => {
		const rootRoute = createRootRoute({
			component: () => (
				<>
					<Toaster />
					<DeploymentsDataTable {...props} />
				</>
			),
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

	const renderDeploymentsDataTableRouter = (
		props: DeploymentsDataTableProps,
	) => {
		const rootRoute = createRootRoute({
			component: () => (
				<>
					<Toaster />
					<DeploymentsDataTable {...props} />
				</>
			),
		});

		const router = createRouter({
			routeTree: rootRoute,
			history: createMemoryHistory({
				initialEntries: ["/deployments"],
			}),
			context: { queryClient: new QueryClient() },
		});

		return [
			render(<RouterProvider router={router} />, {
				wrapper: createWrapper(),
			}),
			router,
		] as const;
	};

	it("renders deployment name and flow name", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);
		expect(screen.getByText("Test Deployment")).toBeInTheDocument();
		expect(screen.getByText("test-flow")).toBeInTheDocument();
	});

	it("renders status badge", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		expect(screen.getByText("Ready")).toBeInTheDocument();
	});

	it("renders tags", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		expect(screen.getByText("tag1")).toBeInTheDocument();
		expect(screen.getByText("tag2")).toBeInTheDocument();
	});

	it("limits activity runs to the charted window so future scheduled runs don't crowd out recent runs", async () => {
		const rectSpy = vi
			.spyOn(Element.prototype, "getBoundingClientRect")
			.mockReturnValue({
				width: 240,
				height: 48,
				top: 0,
				left: 0,
				bottom: 48,
				right: 240,
				x: 0,
				y: 0,
				toJSON: () => {},
			});
		const activityRequests: {
			limit?: number;
			flow_runs?: {
				start_time?: { after_?: string; before_?: string };
			};
		}[] = [];
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async ({ request }) => {
				const body = (await request.json()) as {
					limit?: number;
					deployments?: { id?: { any_?: string[] } };
					flow_runs?: {
						start_time?: { after_?: string; before_?: string };
					};
				};
				if (body.deployments?.id?.any_?.includes(mockDeployment.id)) {
					activityRequests.push(body);
				}
				return HttpResponse.json([]);
			}),
		);

		try {
			const before = Date.now();
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			});

			await waitFor(() => expect(activityRequests).toHaveLength(1));

			expect(activityRequests[0].limit).toBe(20);
			const window = activityRequests[0].flow_runs?.start_time;
			expect(window?.after_).toBeDefined();
			expect(window?.before_).toBeDefined();
			const after = new Date(window?.after_ ?? "").getTime();
			const beforeTime = new Date(window?.before_ ?? "").getTime();
			expect(beforeTime).toBeGreaterThanOrEqual(before - 1000);
			expect(beforeTime).toBeLessThanOrEqual(Date.now());
			expect(beforeTime - after).toBe(7 * 24 * 60 * 60 * 1000);
		} finally {
			rectSpy.mockRestore();
		}
	});

	it("does not request activity runs with limit 0 when chart width is unmeasured", async () => {
		const rectSpy = vi
			.spyOn(Element.prototype, "getBoundingClientRect")
			.mockReturnValue({
				width: 0,
				height: 48,
				top: 0,
				left: 0,
				bottom: 48,
				right: 0,
				x: 0,
				y: 0,
				toJSON: () => {},
			});
		const activityRequests: Array<{ limit?: number }> = [];
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async ({ request }) => {
				const body = (await request.json()) as {
					limit?: number;
					deployments?: { id?: { any_?: string[] } };
				};
				if (body.deployments?.id?.any_?.includes(mockDeployment.id)) {
					activityRequests.push({ limit: body.limit });
				}
				return HttpResponse.json([]);
			}),
		);

		try {
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			});

			await screen.findByText("Test Deployment");
			await act(async () => {
				await new Promise((resolve) => setTimeout(resolve, 200));
			});

			expect(activityRequests).toHaveLength(0);
		} finally {
			rectSpy.mockRestore();
		}
	});

	it("preserves cell DOM nodes and does not repeat activity requests on re-render", async () => {
		const rectSpy = vi
			.spyOn(Element.prototype, "getBoundingClientRect")
			.mockReturnValue({
				width: 240,
				height: 48,
				top: 0,
				left: 0,
				bottom: 48,
				right: 240,
				x: 0,
				y: 0,
				toJSON: () => {},
			});
		const activityRequests: Array<{ limit?: number }> = [];
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async ({ request }) => {
				const body = (await request.json()) as {
					limit?: number;
					deployments?: { id?: { any_?: string[] } };
				};
				if (body.deployments?.id?.any_?.includes(mockDeployment.id)) {
					activityRequests.push({ limit: body.limit });
				}
				return HttpResponse.json([]);
			}),
		);

		try {
			let setSearchValue: ((value: string) => void) | undefined;
			const Harness = () => {
				const [search, setSearch] = useState("");
				setSearchValue = setSearch;

				return (
					<DeploymentsDataTable
						{...defaultProps}
						deployments={[{ ...mockDeployment }]}
						columnFilters={
							search ? [{ id: "flowOrDeploymentName", value: search }] : []
						}
					/>
				);
			};

			const queryClient = new QueryClient({
				defaultOptions: { queries: { retry: false } },
			});
			const rootRoute = createRootRoute({ component: Harness });
			const router = createRouter({
				routeTree: rootRoute,
				history: createMemoryHistory({ initialEntries: ["/"] }),
				context: { queryClient },
			});

			render(<RouterProvider router={router} />, {
				wrapper: createWrapper({ queryClient }),
			});

			const initialLink = await screen.findByText("Test Deployment");
			const initialRow = initialLink.closest("tr");

			await waitFor(() => expect(activityRequests).toHaveLength(1));
			expect(activityRequests[0].limit).toBe(20);

			act(() => {
				setSearchValue?.("test");
			});

			await waitFor(() =>
				expect(screen.getByPlaceholderText("Search deployments")).toHaveValue(
					"test",
				),
			);
			await new Promise((resolve) => setTimeout(resolve, 200));

			const linkAfterRerender = screen.getByText("Test Deployment");
			const rowAfterRerender = linkAfterRerender.closest("tr");

			expect(rowAfterRerender).toBe(initialRow);
			expect(linkAfterRerender).toBe(initialLink);
			expect(activityRequests).toHaveLength(1);
		} finally {
			rectSpy.mockRestore();
		}
	});

	it("reuses the cached activity query key across unmount and remount", async () => {
		const rectSpy = vi
			.spyOn(Element.prototype, "getBoundingClientRect")
			.mockReturnValue({
				width: 240,
				height: 48,
				top: 0,
				left: 0,
				bottom: 48,
				right: 240,
				x: 0,
				y: 0,
				toJSON: () => {},
			});
		const activityRequests: Array<{ limit?: number }> = [];
		server.use(
			http.post(buildApiUrl("/flow_runs/filter"), async ({ request }) => {
				const body = (await request.json()) as {
					limit?: number;
					deployments?: { id?: { any_?: string[] } };
				};
				if (body.deployments?.id?.any_?.includes(mockDeployment.id)) {
					activityRequests.push({ limit: body.limit });
				}
				return HttpResponse.json([]);
			}),
		);

		try {
			const queryClient = new QueryClient({
				defaultOptions: { queries: { retry: false } },
			});
			const wrapper = createWrapper({ queryClient });

			const { unmount } = render(
				<DeploymentsDataTableRouter {...defaultProps} />,
				{ wrapper },
			);

			await waitFor(() => expect(activityRequests).toHaveLength(1));
			expect(activityRequests[0].limit).toBe(20);

			unmount();
			await new Promise((resolve) => setTimeout(resolve, 20));

			render(<DeploymentsDataTableRouter {...defaultProps} />, { wrapper });
			await screen.findByText("Test Deployment");

			const fetchedQueries = queryClient
				.getQueryCache()
				.findAll({ queryKey: ["flowRuns", "list", "filter"] })
				.filter((query) => query.state.dataUpdatedAt > 0);
			expect(fetchedQueries).toHaveLength(1);
			expect(activityRequests).toHaveLength(1);
		} finally {
			rectSpy.mockRestore();
		}
	});

	it("renders with empty deployments array", async () => {
		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter {...defaultProps} deployments={[]} />,
				{
					wrapper: createWrapper(),
				},
			),
		);

		expect(screen.queryByText("No Results")).not.toBeInTheDocument();
	});

	it("renders multiple deployments", async () => {
		const multipleDeployments = [
			mockDeployment,
			{
				...mockDeployment,
				id: "test-id-2",
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				name: "Second Deployment",
				flow: {
					id: "flow-id-2",
					created: new Date().toISOString(),
					updated: new Date().toISOString(),
					name: "second-flow",
				},
			},
		];

		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					deployments={multipleDeployments}
				/>,
				{
					wrapper: createWrapper(),
				},
			),
		);

		expect(screen.getByText("Test Deployment")).toBeInTheDocument();
		expect(screen.getByText("Second Deployment")).toBeInTheDocument();
		expect(screen.getByText("test-flow")).toBeInTheDocument();
		expect(screen.getByText("second-flow")).toBeInTheDocument();
		expect(screen.getByText("1 Deployment")).toBeInTheDocument();
	});

	it("calls onQuickRun when quick run action is clicked", async () => {
		server.use(
			http.post(buildApiUrl("/deployments/:id/create_flow_run"), () => {
				return HttpResponse.json(createFakeFlowRun({ name: "new-flow-run" }));
			}),
		);

		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		const quickRunButton = screen.getByRole("menuitem", { name: "Quick Run" });
		await userEvent.click(quickRunButton);

		await waitFor(() => {
			expect(screen.getByText("new-flow-run")).toBeVisible();
			expect(screen.getByRole("button", { name: "View run" })).toBeVisible();
		});
	});

	it("does not navigate when the quick run dialog backdrop is clicked", async () => {
		const deployment = {
			...mockDeployment,
			parameters: { project: "default-project" },
			parameter_openapi_schema: {
				title: "Parameters",
				type: "object",
				properties: {
					project: { title: "Project", type: "string" },
				},
				required: ["project"],
			},
		};
		const [, router] = renderDeploymentsDataTableRouter({
			...defaultProps,
			deployments: [deployment],
		});

		await screen.findByRole("button", { name: "Open menu" });
		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		await userEvent.click(screen.getByRole("menuitem", { name: "Quick Run" }));
		await screen.findByRole("heading", { name: "Run Deployment" });

		const dialog = screen.getByRole("dialog");
		const overlay = dialog.parentElement?.querySelector<HTMLElement>(
			'[data-slot="dialog-overlay"]',
		);
		expect(overlay).not.toBeNull();
		if (!overlay) {
			throw new Error("Expected dialog overlay to be rendered");
		}

		await userEvent.click(overlay);

		await waitFor(() =>
			expect(router.state.location.pathname).toBe("/deployments"),
		);
	});

	it("does not navigate when an enum value is selected in the quick run dialog", async () => {
		mockPointerEvents();
		const deployment = {
			...mockDeployment,
			parameters: {},
			parameter_openapi_schema: {
				title: "Parameters",
				type: "object",
				properties: {
					name: { title: "Name", type: "string", enum: ["a", "b", "c"] },
				},
				required: ["name"],
			},
		};
		const [, router] = renderDeploymentsDataTableRouter({
			...defaultProps,
			deployments: [deployment],
		});

		await screen.findByRole("button", { name: "Open menu" });
		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		await userEvent.click(screen.getByRole("menuitem", { name: "Quick Run" }));
		await screen.findByRole("heading", { name: "Run Deployment" });

		await userEvent.click(
			await screen.findByRole("button", { name: "Select Name" }),
		);
		await userEvent.click(await screen.findByRole("option", { name: "b" }));

		expect(router.state.location.pathname).toBe("/deployments");
		expect(
			screen.getByRole("heading", { name: "Run Deployment" }),
		).toBeVisible();
	});

	it("has an action menu item that links to create a custom run", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		expect(screen.getByRole("menuitem", { name: "Custom Run" })).toBeVisible();
		expect(screen.getByRole("link", { name: /custom run/i })).toBeVisible();
	});

	it("has an action menu item that links to edit deployment", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		expect(screen.getByRole("menuitem", { name: "Edit" })).toBeVisible();
		expect(screen.getByRole("link", { name: /edit/i })).toBeVisible();
	});

	it("handles deletion", async () => {
		const [, router] = renderDeploymentsDataTableRouter(defaultProps);

		await screen.findByRole("button", { name: "Open menu" });

		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		const deleteButton = screen.getByRole("menuitem", { name: "Delete" });
		await userEvent.click(deleteButton);

		expect(router.state.location.pathname).toBe("/deployments");

		const confirmDeleteButton = screen.getByRole("button", {
			name: "Delete",
		});
		await userEvent.click(confirmDeleteButton);

		expect(await screen.findByText("Deployment deleted")).toBeInTheDocument();
	});

	it("has an action menu item that links to duplicate deployment", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		await userEvent.click(screen.getByRole("button", { name: "Open menu" }));
		expect(screen.getByRole("menuitem", { name: "Duplicate" })).toBeVisible();
		expect(screen.getByRole("link", { name: /duplicate/i })).toBeVisible();
	});

	it("calls onPaginationChange when pagination buttons are clicked", async () => {
		const onPaginationChange = vi.fn();
		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					onPaginationChange={onPaginationChange}
				/>,
				{ wrapper: createWrapper() },
			),
		);

		await userEvent.click(
			screen.getByRole("button", { name: "Go to next page" }),
		);

		expect(onPaginationChange).toHaveBeenCalledWith({
			pageIndex: 3,
			pageSize: 10,
		});

		await userEvent.click(
			screen.getByRole("button", { name: "Go to previous page" }),
		);

		expect(onPaginationChange).toHaveBeenCalledWith({
			pageIndex: 1,
			pageSize: 10,
		});

		await userEvent.click(
			screen.getByRole("button", { name: "Go to first page" }),
		);

		expect(onPaginationChange).toHaveBeenCalledWith({
			pageIndex: 0,
			pageSize: 10,
		});

		await userEvent.click(
			screen.getByRole("button", { name: "Go to last page" }),
		);

		expect(onPaginationChange).toHaveBeenCalledWith({
			pageIndex: 4,
			pageSize: 10,
		});
	});

	it("calls onSortChange when sort is changed", async () => {
		const user = userEvent.setup();

		mockPointerEvents();
		const onSortChange = vi.fn();
		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					onSortChange={onSortChange}
				/>,
				{ wrapper: createWrapper() },
			),
		);

		const select = screen.getByRole("combobox", {
			name: "Deployment sort order",
		});
		await userEvent.click(select);
		await userEvent.click(screen.getByText("Created"));

		expect(onSortChange).toHaveBeenCalledWith("CREATED_DESC");

		await user.click(select);
		await user.click(screen.getByText("Updated"));
		expect(onSortChange).toHaveBeenCalledWith("UPDATED_DESC");

		await user.click(select);
		await user.click(screen.getByText("Z to A"));
		expect(onSortChange).toHaveBeenCalledWith("NAME_DESC");
	});

	it("calls onColumnFiltersChange on deployment name search", async () => {
		const user = userEvent.setup();

		const onColumnFiltersChange = vi.fn();
		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					columnFilters={[{ id: "flowOrDeploymentName", value: "start value" }]}
					onColumnFiltersChange={onColumnFiltersChange}
				/>,
				{ wrapper: createWrapper() },
			),
		);

		// Clear any initial calls from mounting
		onColumnFiltersChange.mockClear();

		const nameSearchInput = screen.getByPlaceholderText("Search deployments");
		expect(nameSearchInput).toHaveValue("start value");

		await user.clear(nameSearchInput);
		await user.type(nameSearchInput, "my-deployment");

		// Wait for the debounced callback to be called (SearchInput has 200ms debounce)
		await waitFor(() => {
			expect(onColumnFiltersChange).toHaveBeenCalledWith([
				{ id: "flowOrDeploymentName", value: "my-deployment" },
			]);
		});
	});

	it("renders rows with cursor-pointer class for onRowClick", async () => {
		await waitFor(() =>
			render(<DeploymentsDataTableRouter {...defaultProps} />, {
				wrapper: createWrapper(),
			}),
		);

		// Data rows should have cursor-pointer class since onRowClick is wired
		const rows = screen.getAllByRole("row");
		// First row is the header; data rows start at index 1
		const dataRow = rows[1];
		expect(dataRow).toHaveClass("cursor-pointer");
	});

	describe("column resizing", () => {
		const STORAGE_KEY = "deployments-table-column-sizing";

		const installLocalStorageBacking = () => {
			const store = new Map<string, string>();
			vi.spyOn(localStorage, "getItem").mockImplementation(
				(key) => store.get(key) ?? null,
			);
			vi.spyOn(localStorage, "setItem").mockImplementation((key, value) => {
				store.set(key, value);
			});
			vi.spyOn(localStorage, "removeItem").mockImplementation((key) => {
				store.delete(key);
			});
			return store;
		};

		afterEach(() => {
			vi.restoreAllMocks();
		});

		it("renders a draggable resize handle for the Deployment column", async () => {
			installLocalStorageBacking();

			await waitFor(() =>
				render(<DeploymentsDataTableRouter {...defaultProps} />, {
					wrapper: createWrapper(),
				}),
			);

			expect(
				screen.getByTestId("column-resize-handle-name"),
			).toBeInTheDocument();
		});

		it("does not render a resize handle for the actions column", async () => {
			installLocalStorageBacking();

			await waitFor(() =>
				render(<DeploymentsDataTableRouter {...defaultProps} />, {
					wrapper: createWrapper(),
				}),
			);

			expect(
				screen.queryByTestId("column-resize-handle-actions"),
			).not.toBeInTheDocument();
		});

		it("persists resized column widths to localStorage", async () => {
			const store = installLocalStorageBacking();

			await waitFor(() =>
				render(<DeploymentsDataTableRouter {...defaultProps} />, {
					wrapper: createWrapper(),
				}),
			);

			const handle = screen.getByTestId("column-resize-handle-name");

			fireEvent.mouseDown(handle, { clientX: 200 });
			fireEvent.mouseMove(document, { clientX: 360 });
			fireEvent.mouseUp(document, { clientX: 360 });

			await waitFor(() => {
				const stored = store.get(STORAGE_KEY);
				expect(stored).toBeDefined();
				const parsed = JSON.parse(stored ?? "{}") as Record<string, number>;
				expect(parsed.name).toBe(360);
			});
		});

		it("restores resized column widths from localStorage on mount", async () => {
			const store = installLocalStorageBacking();
			store.set(STORAGE_KEY, JSON.stringify({ name: 420 }));

			await waitFor(() =>
				render(<DeploymentsDataTableRouter {...defaultProps} />, {
					wrapper: createWrapper(),
				}),
			);

			const nameHeader = screen.getByRole("columnheader", {
				name: "Deployment",
			});
			expect(nameHeader).toHaveStyle({ width: "420px" });
		});
	});

	it("keeps the search input visible and allows clearing filters when there are no matches", async () => {
		const user = userEvent.setup();
		const onClearFilters = vi.fn();

		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					deployments={[]}
					currentDeploymentsCount={1}
					filteredCount={0}
					pageCount={0}
					onClearFilters={onClearFilters}
				/>,
				{ wrapper: createWrapper() },
			),
		);

		expect(
			screen.getByPlaceholderText("Search deployments"),
		).toBeInTheDocument();
		expect(
			screen.getByText("No deployments match your filters"),
		).toBeInTheDocument();

		await user.click(screen.getByRole("button", { name: "Clear filters" }));
		expect(onClearFilters).toHaveBeenCalled();
	});

	it("calls onColumnFiltersChange on tags search", async () => {
		const user = userEvent.setup();
		mockPointerEvents();

		const onColumnFiltersChange = vi.fn();
		await waitFor(() =>
			render(
				<DeploymentsDataTableRouter
					{...defaultProps}
					columnFilters={[{ id: "tags", value: ["tag3"] }]}
					onColumnFiltersChange={onColumnFiltersChange}
				/>,
				{ wrapper: createWrapper() },
			),
		);

		// Clear any initial calls from mounting
		onColumnFiltersChange.mockClear();

		expect(await screen.findByText("tag3")).toBeVisible();

		await user.click(screen.getByRole("button", { name: "Filter by tags" }));
		await user.type(
			screen.getByPlaceholderText("Search or enter new tag"),
			"tag4",
		);
		await user.keyboard("{enter}");

		expect(onColumnFiltersChange).toHaveBeenCalledWith([
			{ id: "tags", value: ["tag3", "tag4"] },
		]);
	});

	describe("pinned deployments", () => {
		let restoreLocalStorage: () => void;

		beforeEach(() => {
			restoreLocalStorage = mockInMemoryLocalStorage();
		});

		afterEach(() => {
			restoreLocalStorage();
		});

		it("pins a deployment from its row without navigating to it", async () => {
			const user = userEvent.setup();
			const [, router] = renderDeploymentsDataTableRouter(defaultProps);

			await user.click(
				await screen.findByRole("button", { name: "Pin deployment" }),
			);

			expect(
				screen.getByRole("button", { name: "Unpin deployment" }),
			).toHaveAttribute("aria-pressed", "true");
			expect(router.state.location.pathname).toBe("/deployments");
		});
	});
});
