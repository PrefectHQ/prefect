import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { createAppRouter, router } from "@/router";

const renderRunsPage = async () => {
	const user = userEvent.setup();
	const result = await waitFor(() =>
		render(<RouterProvider router={router} />, {
			wrapper: createWrapper(),
		}),
	);
	await user.click(screen.getByRole("link", { name: "Runs" }));
	return result;
};

const setupFlowRunsHandlers = (
	flowRuns = [
		{
			id: "1",
			name: "test-flow-run-1",
			flow_id: "flow-1",
			state: { type: "COMPLETED", name: "Completed" },
			tags: [],
		},
		{
			id: "2",
			name: "test-flow-run-2",
			flow_id: "flow-1",
			state: { type: "RUNNING", name: "Running" },
			tags: [],
		},
	],
) => {
	server.use(
		http.post(buildApiUrl("/flow_runs/count"), () => {
			return HttpResponse.json(flowRuns.length);
		}),
		http.post(buildApiUrl("/flow_runs/paginate"), () => {
			return HttpResponse.json({
				results: flowRuns,
				count: flowRuns.length,
				pages: 1,
				page: 1,
				limit: 10,
			});
		}),
		http.post(buildApiUrl("/flows/filter"), () => {
			return HttpResponse.json([{ id: "flow-1", name: "Test Flow", tags: [] }]);
		}),
		http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
			return HttpResponse.json({ "1": 0, "2": 0 });
		}),
		http.delete(buildApiUrl("/flow_runs/:id"), () => {
			return new HttpResponse(null, { status: 204 });
		}),
	);
};

describe("Runs page", () => {
	it("opens without filters when the user's saved default is empty", async () => {
		setupFlowRunsHandlers();
		const queryClient = new QueryClient();
		const testRouter = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/runs"] }),
		});
		await vi.spyOn(localStorage, "getItem").withImplementation(
			(key) =>
				({
					"prefect-ui-v2-default-filter-id": JSON.stringify("all-runs"),
					"prefect-ui-v2-saved-filters": JSON.stringify([
						{ id: "all-runs", name: "All runs", filters: {} },
					]),
				})[key] ?? null,
			async () => {
				render(<RouterProvider router={testRouter} />, {
					wrapper: createWrapper({ queryClient }),
				});
				expect(await screen.findByText("test-flow-run-1")).toBeVisible();
				expect(testRouter.state.location.search.range).toBeUndefined();
			},
		);
	});

	it("requests run history within the default filter's date range from the first request", async () => {
		setupFlowRunsHandlers();
		const historyStarts: (string | undefined)[] = [];
		server.use(
			http.post(buildApiUrl("/ui/flow_runs/history"), async ({ request }) => {
				const body = (await request.json()) as {
					flow_runs?: { expected_start_time?: { after_?: string } };
				};
				historyStarts.push(body.flow_runs?.expected_start_time?.after_);
				return HttpResponse.json([]);
			}),
		);
		await router.navigate({ to: "/dashboard" });

		await renderRunsPage();

		await waitFor(() => {
			expect(router.state.location.search).toMatchObject({
				range: "past-7-days",
			});
			expect(historyStarts.length).toBeGreaterThan(0);
		});
		expect(historyStarts).not.toContain(undefined);
	});

	it("does not continuously re-request history or task runs when a relative date range crosses second boundaries", async () => {
		let nowMs = new Date("2026-12-16T12:00:00.000Z").getTime();
		vi.useFakeTimers({
			shouldAdvanceTime: true,
			now: nowMs,
			toFake: ["Date"],
		});

		try {
			const counts = {
				flowRunsPaginate: 0,
				flowRunsHistory: 0,
				taskRunsPaginate: 0,
			};
			const historyRanges: Array<{ after_?: string; before_?: string }> = [];
			const taskRunsRanges: Array<{ after_?: string; before_?: string }> = [];

			const advanceOneSecondUpTo = (maxAdvances: number) => {
				if (
					counts.flowRunsHistory + counts.taskRunsPaginate <=
					maxAdvances * 2
				) {
					nowMs += 1_000;
					vi.setSystemTime(nowMs);
				}
			};

			setupFlowRunsHandlers();
			server.use(
				http.post(buildApiUrl("/task_runs/count"), () => HttpResponse.json(2)),
				http.post(buildApiUrl("/flow_runs/paginate"), () => {
					counts.flowRunsPaginate += 1;
					return HttpResponse.json({
						results: [
							{
								id: "1",
								name: "test-flow-run-1",
								flow_id: "flow-1",
								state: { type: "COMPLETED", name: "Completed" },
								tags: [],
							},
						],
						count: 1,
						pages: 1,
						page: 1,
						limit: 100,
					});
				}),
				http.post(buildApiUrl("/ui/flow_runs/history"), async ({ request }) => {
					counts.flowRunsHistory += 1;
					const body = (await request.json()) as {
						flow_runs?: {
							expected_start_time?: { after_?: string; before_?: string };
						};
					};
					if (body.flow_runs?.expected_start_time) {
						historyRanges.push(body.flow_runs.expected_start_time);
					}
					advanceOneSecondUpTo(5);
					return HttpResponse.json([]);
				}),
				http.post(buildApiUrl("/task_runs/paginate"), async ({ request }) => {
					counts.taskRunsPaginate += 1;
					const body = (await request.json()) as {
						flow_runs?: {
							expected_start_time?: { after_?: string; before_?: string };
						};
					};
					if (body.flow_runs?.expected_start_time) {
						taskRunsRanges.push(body.flow_runs.expected_start_time);
					}
					advanceOneSecondUpTo(5);
					return HttpResponse.json({
						results: [],
						count: 0,
						pages: 0,
						page: 1,
						limit: 100,
					});
				}),
			);

			const queryClient = new QueryClient({
				defaultOptions: { queries: { retry: false, refetchOnMount: false } },
			});
			const testRouter = createAppRouter({
				queryClient,
				history: createMemoryHistory({
					initialEntries: [
						"/runs?range=past-7-days&limit=100&task-runs-limit=100",
					],
				}),
			});

			render(<RouterProvider router={testRouter} />, {
				wrapper: createWrapper({ queryClient }),
			});

			expect(await screen.findByText("test-flow-run-1")).toBeVisible();
			await new Promise((resolve) => setTimeout(resolve, 250));

			expect(counts).toEqual({
				flowRunsPaginate: 1,
				flowRunsHistory: 1,
				taskRunsPaginate: 1,
			});
			expect(historyRanges).toHaveLength(1);
			expect(historyRanges[0].after_).toBeTruthy();
			expect(historyRanges[0].before_).toBeTruthy();
			expect(taskRunsRanges).toHaveLength(1);
			expect(taskRunsRanges[0].after_).toBeTruthy();
			expect(taskRunsRanges[0].before_).toBeTruthy();
		} finally {
			vi.useRealTimers();
		}
	});

	it("should render with empty state when no flow runs or task runs exist", async () => {
		await renderRunsPage();
		await waitFor(() => {
			expect(
				screen.getByText("Run a task or flow to get started"),
			).toBeVisible();
		});
	});

	it("should render tabs when flow runs exist", async () => {
		server.use(
			http.post(buildApiUrl("/flow_runs/count"), () => {
				return HttpResponse.json(5);
			}),
			http.post(buildApiUrl("/flow_runs/paginate"), () => {
				return HttpResponse.json({
					results: [
						{
							id: "1",
							name: "test-flow-run-1",
							flow_id: "flow-1",
							state: { type: "COMPLETED", name: "Completed" },
							tags: [],
						},
					],
					count: 1,
					pages: 1,
					page: 1,
					limit: 10,
				});
			}),
			http.post(buildApiUrl("/flows/filter"), () => {
				return HttpResponse.json([
					{ id: "flow-1", name: "Test Flow", tags: [] },
				]);
			}),
			http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
				return HttpResponse.json({ "1": 0 });
			}),
		);

		await renderRunsPage();

		await waitFor(
			() => {
				expect(screen.getByRole("tab", { name: "Flow Runs" })).toBeVisible();
				expect(screen.getByRole("tab", { name: "Task Runs" })).toBeVisible();
			},
			{ timeout: 10_000 },
		);
	});

	it("should show flow runs list when flow runs exist", async () => {
		server.use(
			http.post(buildApiUrl("/flow_runs/count"), () => {
				return HttpResponse.json(1);
			}),
			http.post(buildApiUrl("/flow_runs/paginate"), () => {
				return HttpResponse.json({
					results: [
						{
							id: "1",
							name: "test-flow-run-1",
							flow_id: "flow-1",
							state: { type: "COMPLETED", name: "Completed" },
							tags: [],
						},
					],
					count: 1,
					pages: 1,
					page: 1,
					limit: 10,
				});
			}),
			http.post(buildApiUrl("/flows/filter"), () => {
				return HttpResponse.json([
					{ id: "flow-1", name: "Test Flow", tags: [] },
				]);
			}),
			http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
				return HttpResponse.json({ "1": 0 });
			}),
		);

		await renderRunsPage();

		await waitFor(() => {
			expect(screen.getByText("test-flow-run-1")).toBeVisible();
		});
	});

	it("shows an error with the filters until flow runs load", async () => {
		const user = userEvent.setup();
		setupFlowRunsHandlers();
		const respond: Array<(response: Response) => void> = [];
		server.use(
			http.post(
				buildApiUrl("/flow_runs/paginate"),
				() => new Promise<Response>((resolve) => respond.push(resolve)),
			),
		);
		vi.useFakeTimers({ toFake: ["Date"] });
		const queryClient = new QueryClient({
			defaultOptions: { queries: { retry: false } },
		});
		const testRouter = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/runs"] }),
		});

		try {
			render(<RouterProvider router={testRouter} />, {
				wrapper: createWrapper({ queryClient }),
			});
			await waitFor(() => {
				expect(respond).toHaveLength(1);
				expect(testRouter.state.location.search).toMatchObject({
					range: "past-7-days",
					limit: 100,
				});
			});
			expect(
				screen.queryByText("No flow runs match your filters"),
			).not.toBeInTheDocument();
			expect(screen.queryByText("0 Flow runs")).not.toBeInTheDocument();

			// A slow request: the page renders the error a minute after it
			// resolved "Past 7 days" for the request.
			vi.setSystemTime(Date.now() + 60_000);
			respond[0](HttpResponse.json({}, { status: 503 }));
			await user.click(await screen.findByRole("button", { name: "Retry" }));
			await waitFor(() => expect(respond).toHaveLength(2));
			expect(screen.getByText(/Retrying in/)).toBeVisible();
			expect(screen.getByLabelText("Search by flow run name")).toBeVisible();

			respond[1](
				HttpResponse.json({
					results: [
						{
							id: "1",
							name: "test-flow-run-1",
							flow_id: "flow-1",
							state: { type: "COMPLETED", name: "Completed" },
							tags: [],
						},
					],
					count: 1,
					pages: 1,
					page: 1,
					limit: 10,
				}),
			);
			expect(await screen.findByText("test-flow-run-1")).toBeVisible();
			expect(screen.queryByText(/Retrying in/)).not.toBeInTheDocument();
		} finally {
			vi.useRealTimers();
		}
	});

	it("should allow switching to task runs tab and show task runs UI", async () => {
		const user = userEvent.setup();
		server.use(
			http.post(buildApiUrl("/flow_runs/count"), () => {
				return HttpResponse.json(1);
			}),
			http.post(buildApiUrl("/flow_runs/paginate"), () => {
				return HttpResponse.json({
					results: [
						{
							id: "1",
							name: "test-flow-run-1",
							flow_id: "flow-1",
							state: { type: "COMPLETED", name: "Completed" },
							tags: [],
						},
					],
					count: 1,
					pages: 1,
					page: 1,
					limit: 10,
				});
			}),
			http.post(buildApiUrl("/flows/filter"), () => {
				return HttpResponse.json([
					{ id: "flow-1", name: "Test Flow", tags: [] },
				]);
			}),
			http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
				return HttpResponse.json({ "1": 0 });
			}),
			http.post(buildApiUrl("/task_runs/paginate"), () => {
				return HttpResponse.json({
					results: [
						{
							id: "task-1",
							name: "test-task-run-1",
							flow_run_id: null,
							task_key: "test-task",
							state: { type: "COMPLETED", name: "Completed" },
							tags: [],
						},
					],
					count: 1,
					pages: 1,
					page: 1,
					limit: 10,
				});
			}),
		);

		await renderRunsPage();

		await waitFor(() => {
			expect(screen.getByRole("tab", { name: "Task Runs" })).toBeVisible();
		});

		await user.click(screen.getByRole("tab", { name: "Task Runs" }));

		await waitFor(() => {
			// Should show task runs search input
			expect(
				screen.getByPlaceholderText("Search by task run name"),
			).toBeVisible();
		});
	});

	describe("Search functionality", () => {
		it("should render search input when flow runs exist", async () => {
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(
					screen.getByPlaceholderText("Search by flow run name"),
				).toBeVisible();
			});
		});

		it("should allow typing in search input", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(
					screen.getByPlaceholderText("Search by flow run name"),
				).toBeVisible();
			});

			const searchInput = screen.getByPlaceholderText(
				"Search by flow run name",
			);
			await user.type(searchInput, "test-search");

			expect(searchInput).toHaveValue("test-search");
		});

		it("should have correct aria-label for accessibility", async () => {
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(screen.getByLabelText("Search by flow run name")).toBeVisible();
			});
		});
	});

	describe("Pagination reset", () => {
		it("should reset both flow and task run pagination when shared filters change", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await router.navigate({
				to: "/runs",
				search: { tab: "flow-runs", page: 2, "task-runs-page": 3 },
			});

			await waitFor(() => {
				const currentSearch = router.state.location.search as Record<
					string,
					unknown
				>;
				expect(currentSearch.page).toBe(2);
				expect(currentSearch["task-runs-page"]).toBe(3);
			});

			const tagsInput = screen.getByPlaceholderText("All tags");
			await user.type(tagsInput, "tag-1{enter}");

			await waitFor(() => {
				const currentSearch = router.state.location.search as Record<
					string,
					unknown
				>;
				expect(currentSearch.tags).toBe("tag-1");
				expect(currentSearch.page).toBe(1);
				expect(currentSearch["task-runs-page"]).toBe(1);
			});
		});
	});

	describe("Clear filters", () => {
		it("should show clear filters button on task-runs empty state and reset all filters when clicked", async () => {
			const user = userEvent.setup();

			// Set up handlers: task runs exist (count > 0) but paginate returns 0 (filtered empty)
			server.use(
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(1);
				}),
				http.post(buildApiUrl("/flow_runs/paginate"), () => {
					return HttpResponse.json({
						results: [
							{
								id: "1",
								name: "test-flow-run-1",
								flow_id: "flow-1",
								state: { type: "COMPLETED", name: "Completed" },
								tags: [],
							},
						],
						count: 1,
						pages: 1,
						page: 1,
						limit: 10,
					});
				}),
				http.post(buildApiUrl("/flows/filter"), () => {
					return HttpResponse.json([
						{ id: "flow-1", name: "Test Flow", tags: [] },
					]);
				}),
				http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
					return HttpResponse.json({ "1": 0 });
				}),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(5);
				}),
				http.post(buildApiUrl("/task_runs/paginate"), () => {
					return HttpResponse.json({
						results: [],
						count: 0,
						pages: 0,
						page: 1,
						limit: 10,
					});
				}),
			);

			await renderRunsPage();

			// Navigate to task-runs tab with a state filter active
			await router.navigate({
				to: "/runs",
				search: { tab: "task-runs", state: "Running" },
			});

			// Verify the empty state with "Clear filters" button appears
			await waitFor(
				() => {
					expect(
						screen.getByText("No task runs match your filters"),
					).toBeVisible();
					expect(
						screen.getByRole("button", { name: "Clear filters" }),
					).toBeVisible();
				},
				{ timeout: 10_000 },
			);

			// Click "Clear filters"
			await user.click(screen.getByRole("button", { name: "Clear filters" }));

			// Verify state filter was cleared from the URL
			await waitFor(() => {
				const currentSearch = router.state.location.search as Record<
					string,
					unknown
				>;
				expect(currentSearch.state).toBeFalsy();
			});
		});

		it("should clear all shared filters when clearing task-run filters", async () => {
			const user = userEvent.setup();

			server.use(
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(1);
				}),
				http.post(buildApiUrl("/flow_runs/paginate"), () => {
					return HttpResponse.json({
						results: [
							{
								id: "1",
								name: "test-flow-run-1",
								flow_id: "flow-1",
								state: { type: "COMPLETED", name: "Completed" },
								tags: [],
							},
						],
						count: 1,
						pages: 1,
						page: 1,
						limit: 10,
					});
				}),
				http.post(buildApiUrl("/flows/filter"), () => {
					return HttpResponse.json([
						{ id: "flow-1", name: "Test Flow", tags: [] },
					]);
				}),
				http.post(buildApiUrl("/ui/flow_runs/count-task-runs"), () => {
					return HttpResponse.json({ "1": 0 });
				}),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(5);
				}),
				http.post(buildApiUrl("/task_runs/paginate"), () => {
					return HttpResponse.json({
						results: [],
						count: 0,
						pages: 0,
						page: 1,
						limit: 10,
					});
				}),
			);

			await renderRunsPage();

			// Navigate with multiple shared filters active
			await router.navigate({
				to: "/runs",
				search: {
					tab: "task-runs",
					state: "Running",
					flows: "flow-1",
					deployments: "deploy-1",
					tags: "tag-1",
					"flow-run-search": "some-search",
					"hide-subflows": true,
				},
			});

			await waitFor(
				() => {
					expect(
						screen.getByText("No task runs match your filters"),
					).toBeVisible();
				},
				{ timeout: 10_000 },
			);

			await user.click(screen.getByRole("button", { name: "Clear filters" }));

			// Verify ALL filters are cleared (full route reset, matching V1 behavior)
			await waitFor(() => {
				const currentSearch = router.state.location.search as Record<
					string,
					unknown
				>;
				expect(currentSearch.state).toBeFalsy();
				expect(currentSearch.flows).toBeFalsy();
				expect(currentSearch.deployments).toBeFalsy();
				expect(currentSearch.tags).toBeFalsy();
				// V1 behavior: also clears flow-run-specific filters
				expect(currentSearch["flow-run-search"]).toBeFalsy();
				expect(currentSearch["hide-subflows"]).toBeFalsy();
			});
		});
	});

	describe("Row selection", () => {
		it("should show select-all checkbox when flow runs exist", async () => {
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(
					screen.getByRole("checkbox", { name: "Toggle all" }),
				).toBeVisible();
			});
		});

		it("should select individual flow run when checkbox is clicked", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(screen.getByText("test-flow-run-1")).toBeVisible();
			});

			// Find and click the first flow run's checkbox
			const checkboxes = screen.getAllByRole("checkbox");
			// First checkbox is the "Toggle all", subsequent ones are for individual rows
			const firstRowCheckbox = checkboxes[1];
			await user.click(firstRowCheckbox);

			await waitFor(() => {
				expect(screen.getByText("1 selected")).toBeVisible();
			});
		});

		it("should show delete button when rows are selected", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(screen.getByText("test-flow-run-1")).toBeVisible();
			});

			const checkboxes = screen.getAllByRole("checkbox");
			await user.click(checkboxes[1]);

			await waitFor(() => {
				expect(
					screen.getByRole("button", { name: "Delete rows" }),
				).toBeVisible();
			});
		});

		it("should select all rows when toggle all checkbox is clicked", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(
					screen.getByRole("checkbox", { name: "Toggle all" }),
				).toBeVisible();
			});

			await user.click(screen.getByRole("checkbox", { name: "Toggle all" }));

			await waitFor(() => {
				expect(screen.getByText("2 selected")).toBeVisible();
			});
		});

		it("should show confirmation dialog when delete button is clicked", async () => {
			const user = userEvent.setup();
			setupFlowRunsHandlers();
			await renderRunsPage();

			await waitFor(() => {
				expect(screen.getByText("test-flow-run-1")).toBeVisible();
			});

			const checkboxes = screen.getAllByRole("checkbox");
			await user.click(checkboxes[1]);

			await waitFor(() => {
				expect(
					screen.getByRole("button", { name: "Delete rows" }),
				).toBeVisible();
			});

			await user.click(screen.getByRole("button", { name: "Delete rows" }));

			await waitFor(() => {
				expect(screen.getByText("Delete Flow Runs")).toBeVisible();
				expect(
					screen.getByText(
						"Are you sure you want to delete selected flow runs?",
					),
				).toBeVisible();
			});
		});
	});
});
