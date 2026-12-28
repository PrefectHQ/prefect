import { buildApiUrl, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { getColumns } from "@/graphs/utilities/columns";
import { fetchFlowRunEvents, fetchFlowRunGraph } from "./api";

describe("fetchFlowRunGraph", () => {
	const createMockGraphResponse = (overrides = {}) => ({
		start_time: "2023-09-27T15:50:39.425118+00:00",
		end_time: "2023-09-27T15:51:08.999871+00:00",
		root_node_ids: ["node-1"],
		nodes: [
			[
				"node-1",
				{
					kind: "task-run",
					id: "node-1",
					label: "test-task",
					state_type: "COMPLETED",
					start_time: "2023-09-27T15:50:39.995728+00:00",
					end_time: "2023-09-27T15:50:40.532868+00:00",
					parents: [],
					children: [],
					artifacts: [],
				},
			],
		],
		artifacts: [],
		...overrides,
	});

	describe("state mapping", () => {
		it("should map states from the API response", async () => {
			const mockStates = [
				{
					id: "state-1",
					timestamp: "2023-09-27T15:50:38.000000+00:00",
					type: "PENDING",
					name: "Pending",
				},
				{
					id: "state-2",
					timestamp: "2023-09-27T15:50:39.425118+00:00",
					type: "RUNNING",
					name: "Running",
				},
				{
					id: "state-3",
					timestamp: "2023-09-27T15:51:08.999871+00:00",
					type: "COMPLETED",
					name: "Completed",
				},
			];

			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({ states: mockStates }),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(result.states).toBeDefined();
			expect(result.states).toHaveLength(3);
			expect(result.states?.[0]).toEqual({
				id: "state-1",
				timestamp: new Date("2023-09-27T15:50:38.000000+00:00"),
				type: "PENDING",
				name: "Pending",
			});
			expect(result.states?.[1]).toEqual({
				id: "state-2",
				timestamp: new Date("2023-09-27T15:50:39.425118+00:00"),
				type: "RUNNING",
				name: "Running",
			});
			expect(result.states?.[2]).toEqual({
				id: "state-3",
				timestamp: new Date("2023-09-27T15:51:08.999871+00:00"),
				type: "COMPLETED",
				name: "Completed",
			});
		});

		it("should handle empty states array", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(createMockGraphResponse({ states: [] }));
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(result.states).toEqual([]);
		});

		it("should handle undefined states property", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({ states: undefined }),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(result.states).toEqual([]);
		});
	});

	describe("nested task run graphs", () => {
		const createMockNode = (
			id: string,
			overrides: Record<string, unknown> = {},
		) =>
			[
				id,
				{
					kind: "task-run",
					id,
					label: id,
					state_type: "COMPLETED",
					start_time: "2023-09-27T15:50:40.000000+00:00",
					end_time: "2023-09-27T15:50:45.000000+00:00",
					parents: [],
					children: [],
					encapsulating: [],
					artifacts: [],
					...overrides,
				},
			] as const;

		it("folds nested task runs into their encapsulating parent and filters top-level root_node_ids", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({
							root_node_ids: ["job-1", "step-1", "step-2"],
							nodes: [
								createMockNode("job-1", {
									start_time: "2023-09-27T15:50:40.000000+00:00",
									end_time: "2023-09-27T15:50:50.000000+00:00",
								}),
								createMockNode("step-1", {
									encapsulating: [{ id: "job-1" }],
									children: [{ id: "step-3" }],
								}),
								createMockNode("step-2", {
									encapsulating: [{ id: "job-1" }],
								}),
								createMockNode("step-3", {
									encapsulating: [{ id: "job-1" }],
									parents: [{ id: "step-1" }],
								}),
							],
						}),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(Array.from(result.nodes.keys())).toEqual(["job-1"]);
			expect(result.root_node_ids).toEqual(["job-1"]);

			const nestedGraph = result.nested_task_run_graphs?.get("job-1");
			expect(nestedGraph).toBeDefined();
			expect(Array.from(nestedGraph?.nodes.keys() ?? [])).toEqual([
				"step-1",
				"step-2",
				"step-3",
			]);
			expect(nestedGraph?.root_node_ids).toEqual(["step-1", "step-2"]);
			expect(nestedGraph?.start_time).toEqual(
				new Date("2023-09-27T15:50:40.000000+00:00"),
			);
			expect(nestedGraph?.end_time).toEqual(
				new Date("2023-09-27T15:50:50.000000+00:00"),
			);

			// Dependency layout column calculation succeeds on both top-level and nested graphs
			expect(getColumns(result)).toEqual(new Map([["job-1", 0]]));
			expect(nestedGraph && getColumns(nestedGraph)).toEqual(
				new Map([
					["step-1", 0],
					["step-2", 0],
					["step-3", 1],
				]),
			);
		});

		it("supports multi-level nesting with a shared nested_task_run_graphs map", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({
							root_node_ids: ["outer", "middle", "inner"],
							nodes: [
								createMockNode("outer"),
								createMockNode("middle", {
									encapsulating: [{ id: "outer" }],
								}),
								createMockNode("inner", {
									encapsulating: [{ id: "middle" }],
								}),
							],
						}),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(Array.from(result.nodes.keys())).toEqual(["outer"]);
			expect(result.root_node_ids).toEqual(["outer"]);

			const outerNested = result.nested_task_run_graphs?.get("outer");
			const middleNested = result.nested_task_run_graphs?.get("middle");

			expect(Array.from(outerNested?.nodes.keys() ?? [])).toEqual(["middle"]);
			expect(outerNested?.root_node_ids).toEqual(["middle"]);
			expect(Array.from(middleNested?.nodes.keys() ?? [])).toEqual(["inner"]);
			expect(middleNested?.root_node_ids).toEqual(["inner"]);
			expect(outerNested?.nested_task_run_graphs).toBe(
				result.nested_task_run_graphs,
			);
			expect(middleNested?.nested_task_run_graphs).toBe(
				result.nested_task_run_graphs,
			);
		});

		it("keeps nodes with zero or multiple encapsulating entries at top level", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({
							root_node_ids: ["parent-1", "parent-2", "shared-child"],
							nodes: [
								createMockNode("parent-1", { encapsulating: [] }),
								createMockNode("parent-2", { encapsulating: [] }),
								createMockNode("shared-child", {
									encapsulating: [{ id: "parent-1" }, { id: "parent-2" }],
								}),
							],
						}),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(Array.from(result.nodes.keys())).toEqual([
				"parent-1",
				"parent-2",
				"shared-child",
			]);
			expect(result.root_node_ids).toEqual([
				"parent-1",
				"parent-2",
				"shared-child",
			]);
			expect(result.nested_task_run_graphs?.size).toBe(0);
		});

		it("keeps a node at top level without throwing when its encapsulating parent is missing", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({
							root_node_ids: ["orphan"],
							nodes: [
								createMockNode("orphan", {
									encapsulating: [{ id: "missing-parent" }],
								}),
							],
						}),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(Array.from(result.nodes.keys())).toEqual(["orphan"]);
			expect(result.root_node_ids).toEqual(["orphan"]);
			expect(result.nested_task_run_graphs?.size).toBe(0);
		});

		it("preserves flat graphs with an empty nested_task_run_graphs map", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(createMockGraphResponse());
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");

			expect(Array.from(result.nodes.keys())).toEqual(["node-1"]);
			expect(result.root_node_ids).toEqual(["node-1"]);
			expect(result.nested_task_run_graphs?.size).toBe(0);
		});

		it("reconciles cross-boundary dependencies and graph-local roots", async () => {
			server.use(
				http.get(buildApiUrl("/flow_runs/:id/graph-v2"), () => {
					return HttpResponse.json(
						createMockGraphResponse({
							root_node_ids: ["upstream", "job"],
							nodes: [
								createMockNode("upstream", {
									children: [{ id: "step-1" }],
								}),
								createMockNode("job", {
									encapsulating: [],
								}),
								createMockNode("step-1", {
									parents: [{ id: "upstream" }],
									children: [{ id: "step-2" }],
									encapsulating: [{ id: "job" }],
								}),
								createMockNode("step-2", {
									parents: [{ id: "step-1" }],
									children: [{ id: "downstream" }],
									encapsulating: [{ id: "job" }],
								}),
								createMockNode("downstream", {
									parents: [{ id: "step-2" }],
								}),
							],
						}),
					);
				}),
			);

			const result = await fetchFlowRunGraph("test-flow-run-id");
			const nestedGraph = result.nested_task_run_graphs?.get("job");

			expect(Array.from(result.nodes.keys())).toEqual([
				"upstream",
				"job",
				"downstream",
			]);
			expect(result.root_node_ids).toEqual(["upstream", "job", "downstream"]);
			expect(result.nodes.get("upstream")?.children).toEqual([]);
			expect(result.nodes.get("downstream")?.parents).toEqual([]);

			expect(nestedGraph).toBeDefined();
			if (!nestedGraph) {
				throw new Error("Expected nested graph for job");
			}
			expect(nestedGraph.root_node_ids).toEqual(["step-1"]);
			expect(nestedGraph.nodes.get("step-1")?.parents).toEqual([]);
			expect(nestedGraph.nodes.get("step-1")?.children).toEqual([
				{ id: "step-2" },
			]);
			expect(nestedGraph.nodes.get("step-2")?.parents).toEqual([
				{ id: "step-1" },
			]);
			expect(nestedGraph.nodes.get("step-2")?.children).toEqual([]);

			expect(getColumns(result)).toEqual(
				new Map([
					["upstream", 0],
					["job", 0],
					["downstream", 0],
				]),
			);
			expect(getColumns(nestedGraph)).toEqual(
				new Map([
					["step-1", 0],
					["step-2", 1],
				]),
			);
		});
	});
});

describe("fetchFlowRunEvents", () => {
	it("fetches all retry state event pages for a flow run", async () => {
		const retryEvent = (
			id: string,
			state: "AwaitingRetry" | "Retrying",
			timestamp: string,
			runCount: number,
		) => ({
			id,
			event: `prefect.task-run.${state}`,
			occurred: timestamp,
			received: timestamp,
			resource: { "prefect.resource.id": "prefect.task-run.task-id" },
			payload: { task_run: { run_count: runCount } },
		});
		let retryFilter: unknown;

		server.use(
			http.post(buildApiUrl("/events/filter"), async ({ request }) => {
				const body = (await request.json()) as {
					filter?: { event?: { name?: string[] } };
				};
				if (!body.filter?.event?.name) {
					return HttpResponse.json({
						events: [],
						total: 0,
						next_page: null,
					});
				}

				retryFilter = body.filter;
				return HttpResponse.json({
					events: [
						retryEvent(
							"awaiting-retry",
							"AwaitingRetry",
							"2024-01-01T00:00:01.000Z",
							1,
						),
					],
					total: 2,
					next_page: "http://test/api/events/filter/next?page-token=next-token",
				});
			}),
			http.get(buildApiUrl("/events/filter/next"), ({ request }) => {
				expect(new URL(request.url).searchParams.get("page-token")).toBe(
					"next-token",
				);
				return HttpResponse.json({
					events: [
						retryEvent("retrying", "Retrying", "2024-01-01T00:00:02.000Z", 2),
					],
					total: 2,
					next_page: null,
				});
			}),
		);

		const result = await fetchFlowRunEvents({
			nodeId: "flow-run-id",
			since: new Date("2024-01-01T00:00:00.000Z"),
			until: new Date("2024-01-01T00:01:00.000Z"),
		});

		expect(retryFilter).toMatchObject({
			related: {
				id: ["prefect.flow-run.flow-run-id"],
				role: ["flow-run"],
			},
			resource: { id_prefix: ["prefect.task-run."], distinct: false },
			event: {
				name: ["prefect.task-run.AwaitingRetry", "prefect.task-run.Retrying"],
			},
			order: "ASC",
		});
		expect(result.map(({ event }) => event)).toEqual([
			"prefect.task-run.AwaitingRetry",
			"prefect.task-run.Retrying",
		]);
	});
});
