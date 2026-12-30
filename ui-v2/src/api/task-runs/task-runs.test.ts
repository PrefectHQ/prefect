import { QueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { createFakeTaskRun } from "@/mocks";
import type { TaskRun, TaskRunsPaginateFilter } from ".";
import {
	buildGetFlowRunsTaskRunsCountQuery,
	buildPaginateTaskRunsQuery,
	buildPaginateTaskRunsRelativeQuery,
	queryKeyFactory,
	useDeleteTaskRun,
	useSetTaskRunState,
} from ".";

describe("task runs api", () => {
	describe("buildPaginateTaskRunsQuery", () => {
		const mockPaginateTaskRunsAPI = (taskRuns: Array<TaskRun>) => {
			server.use(
				http.post(buildApiUrl("/task_runs/paginate"), () => {
					return HttpResponse.json({
						limit: 10,
						page: 1,
						pages: 1,
						results: taskRuns,
						count: taskRuns.length,
					});
				}),
			);
		};

		it("fetches paginated task runs with default parameters", async () => {
			const mockTaskRuns = [
				createFakeTaskRun(),
				createFakeTaskRun(),
				createFakeTaskRun(),
			];
			mockPaginateTaskRunsAPI(mockTaskRuns);

			const queryClient = new QueryClient();
			const { result } = renderHook(
				() => useSuspenseQuery(buildPaginateTaskRunsQuery()),
				{ wrapper: createWrapper({ queryClient }) },
			);

			await waitFor(() => expect(result.current.isSuccess).toBe(true));

			expect(result.current.data.count).toEqual(3);
			expect(result.current.data.results).toEqual(mockTaskRuns);
		});

		it("fetches paginated task runs with custom filter", async () => {
			const mockTaskRuns = [createFakeTaskRun()];
			mockPaginateTaskRunsAPI(mockTaskRuns);

			const filter = {
				page: 2,
				limit: 5,
				sort: "EXPECTED_START_TIME_ASC" as const,
				task_runs: {
					operator: "and_" as const,
					name: { like_: "test-task" },
				},
			};

			const queryClient = new QueryClient();
			const { result } = renderHook(
				() => useSuspenseQuery(buildPaginateTaskRunsQuery(filter)),
				{ wrapper: createWrapper({ queryClient }) },
			);

			await waitFor(() => expect(result.current.isSuccess).toBe(true));
			expect(result.current.data.results).toEqual(mockTaskRuns);
		});

		it("uses the provided refetch interval", () => {
			const customRefetchInterval = 60_000;

			const { refetchInterval } = buildPaginateTaskRunsQuery(
				{ page: 1, sort: "EXPECTED_START_TIME_DESC" },
				customRefetchInterval,
			);

			expect(refetchInterval).toBe(customRefetchInterval);
		});

		it("uses default refetch interval when not specified", () => {
			const { refetchInterval } = buildPaginateTaskRunsQuery();

			expect(refetchInterval).toBe(30_000);
		});
	});

	describe("buildPaginateTaskRunsRelativeQuery", () => {
		it("keys on the range label, evaluates getFilter on each fetch, and invalidates under lists()", async () => {
			const receivedBodies: TaskRunsPaginateFilter[] = [];
			const mockTaskRuns = [createFakeTaskRun()];
			server.use(
				http.post(buildApiUrl("/task_runs/paginate"), async ({ request }) => {
					receivedBodies.push((await request.json()) as TaskRunsPaginateFilter);
					return HttpResponse.json({
						limit: 10,
						page: 1,
						pages: 1,
						results: mockTaskRuns,
						count: mockTaskRuns.length,
					});
				}),
			);

			const baseFilter: TaskRunsPaginateFilter = {
				page: 1,
				limit: 100,
				sort: "EXPECTED_START_TIME_DESC",
			};
			let fetchCount = 0;
			const getFilter = (): TaskRunsPaginateFilter => {
				fetchCount += 1;
				return {
					...baseFilter,
					flow_runs: {
						operator: "and_",
						expected_start_time: {
							after_: `2026-12-09T12:00:0${fetchCount}.000Z`,
							before_: `2026-12-16T12:00:0${fetchCount}.000Z`,
						},
					},
				};
			};

			const options = buildPaginateTaskRunsRelativeQuery(
				baseFilter,
				"past-7-days",
				getFilter,
			);
			expect(options.queryKey).toEqual(
				queryKeyFactory.paginateRelative(baseFilter, "past-7-days"),
			);
			expect(options.refetchInterval).toBe(30_000);

			const queryClient = new QueryClient();
			const { result } = renderHook(() => useSuspenseQuery(options), {
				wrapper: createWrapper({ queryClient }),
			});

			await waitFor(() => expect(result.current.isSuccess).toBe(true));
			expect(result.current.data.results).toEqual(mockTaskRuns);

			await act(async () => {
				await queryClient.invalidateQueries({
					queryKey: queryKeyFactory.lists(),
				});
			});

			await waitFor(() => expect(receivedBodies).toHaveLength(2));
			expect(receivedBodies[0].flow_runs?.expected_start_time?.before_).toBe(
				"2026-12-16T12:00:01.000Z",
			);
			expect(receivedBodies[1].flow_runs?.expected_start_time?.before_).toBe(
				"2026-12-16T12:00:02.000Z",
			);
		});

		it("uses the provided refetch interval", () => {
			const baseFilter: TaskRunsPaginateFilter = {
				page: 1,
				sort: "EXPECTED_START_TIME_DESC",
			};
			const { refetchInterval } = buildPaginateTaskRunsRelativeQuery(
				baseFilter,
				"past-24-hours",
				() => baseFilter,
				60_000,
			);

			expect(refetchInterval).toBe(60_000);
		});
	});

	describe("buildGetFlowRunsTaskRunsCountQuery", () => {
		it("has a 30s refetch interval by default", () => {
			const { refetchInterval } = buildGetFlowRunsTaskRunsCountQuery(["id-0"]);
			expect(refetchInterval).toBe(30_000);
		});

		it("allows overriding the refetch interval", () => {
			const { refetchInterval } = buildGetFlowRunsTaskRunsCountQuery(
				["id-0"],
				5_000,
			);
			expect(refetchInterval).toBe(5_000);
		});
	});

	describe("useSetTaskRunState", () => {
		const taskRunId = "test-task-run-id";
		const mockApiResponse = { state: { type: "FAILED", name: "Failed" } };

		it("calls the correct API endpoint and returns success", async () => {
			// Setup the mock server response
			server.use(
				http.post(buildApiUrl(`/task_runs/${taskRunId}/set_state`), () => {
					return HttpResponse.json(mockApiResponse);
				}),
			);

			// Mock callbacks
			const onSuccess = vi.fn();
			const onError = vi.fn();
			const onSettled = vi.fn();

			// Set up the hook
			const { result } = renderHook(() => useSetTaskRunState(), {
				wrapper: createWrapper(),
			});

			// Call the mutation
			act(() => {
				result.current.setTaskRunState(
					{
						id: taskRunId,
						state: { type: "FAILED", message: "Test failure" },
						force: true,
					},
					{ onSuccess, onError, onSettled },
				);
			});

			// Assertions
			await waitFor(() => expect(result.current.isSuccess).toBe(true));
			expect(onSuccess).toHaveBeenCalledTimes(1);
			expect(onError).not.toHaveBeenCalled();
			expect(onSettled).toHaveBeenCalledTimes(1);
		});

		it("invalidates queries on settled", async () => {
			const queryClient = new QueryClient();
			const invalidateQueriesSpy = vi.spyOn(queryClient, "invalidateQueries");

			server.use(
				http.post(buildApiUrl(`/task_runs/${taskRunId}/set_state`), () => {
					return HttpResponse.json(mockApiResponse);
				}),
			);

			const { result } = renderHook(() => useSetTaskRunState(), {
				wrapper: createWrapper({ queryClient }),
			});

			// Mock callback
			const onSettled = vi.fn();

			act(() => {
				result.current.setTaskRunState(
					{
						id: taskRunId,
						state: { type: "CANCELLED" },
						force: true,
					},
					{ onSettled },
				);
			});

			await waitFor(() => expect(onSettled).toHaveBeenCalledTimes(1));

			expect(invalidateQueriesSpy).toHaveBeenCalledWith({
				queryKey: queryKeyFactory.lists(),
			});
			expect(invalidateQueriesSpy).toHaveBeenCalledWith({
				queryKey: queryKeyFactory.detail(taskRunId),
			});
		});

		it("handles API error and rolls back optimistic update", async () => {
			const queryClient = new QueryClient();
			const initialData = createFakeTaskRun({
				id: taskRunId,
				state: { id: "initial-state-id", type: "PENDING", name: "Pending" },
			});
			const newState = { type: "RUNNING", name: "Running" } as const;
			const detailQueryKey = queryKeyFactory.detail(taskRunId);

			// Pre-populate cache
			queryClient.setQueryData<TaskRun>(detailQueryKey, initialData);

			// Setup mock server error response
			server.use(
				http.post(buildApiUrl(`/task_runs/${taskRunId}/set_state`), () => {
					return new HttpResponse(
						JSON.stringify({ detail: "Internal server error" }),
						{ status: 500 },
					);
				}),
			);

			const setQueryDataSpy = vi.spyOn(queryClient, "setQueryData");
			const onError = vi.fn();

			const { result } = renderHook(() => useSetTaskRunState(), {
				wrapper: createWrapper({ queryClient }),
			});

			act(() => {
				result.current.setTaskRunState(
					{ id: taskRunId, state: newState, force: true },
					{ onError },
				);
			});

			await waitFor(() => expect(result.current.isError).toBe(true));

			// Check that original data was restored
			// Need to wait for the error handler to finish
			await waitFor(() => {
				expect(setQueryDataSpy).toHaveBeenCalledTimes(2); // Once for optimistic, once for rollback
				expect(setQueryDataSpy).toHaveBeenLastCalledWith(
					detailQueryKey,
					initialData,
				);
			});
			expect(onError).toHaveBeenCalledTimes(1);
			expect(result.current.error).toBeInstanceOf(Error);
		});
	});

	describe("useDeleteTaskRun", () => {
		// TODO: update this test when there's a list query to ensure the cache is invalidated
		it("calls the correct API endpoint and returns success", async () => {
			const taskRunId = "test-task-run-id";

			const { result } = renderHook(() => useDeleteTaskRun(), {
				wrapper: createWrapper(),
			});

			act(() => {
				result.current.deleteTaskRun({ id: taskRunId });
			});

			await waitFor(() => expect(result.current.isSuccess).toBe(true));
		});
	});
});
