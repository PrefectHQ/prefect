import { describe, expect, it } from "vitest";
import type { RunGraphEvent } from "@/graphs/models/event";
import type { RunGraphData, RunGraphNode } from "@/graphs/models/RunGraph";
import {
	applyTaskRunRetryEventsToGraph,
	indexTaskRunRetryEventsByResourceId,
	getNodeBarSegmentWidth,
	getNodeBarSegments,
	getNodeBarWidth,
	mapTaskRunRetryEventsToStates,
} from "./nodeBar";

const startTime = new Date("2024-01-01T00:00:00.000Z");
const now = new Date("2024-01-01T00:00:10.000Z");
const borderRadius = 6;
const columnSize = 10;

function createNode(overrides: Partial<RunGraphNode> = {}): RunGraphNode {
	return {
		kind: "task-run",
		id: "task-run-id",
		label: "task",
		state_type: "COMPLETED",
		start_time: startTime,
		end_time: new Date("2024-01-01T00:00:02.000Z"),
		parents: [],
		children: [],
		artifacts: [],
		...overrides,
	};
}

function retryEvent(
	id: string,
	state: "AwaitingRetry" | "Retrying",
	seconds: number,
	runCount: number,
	taskRunId = "task-run-id",
	empiricalPolicy: {
		retry_delay?: number | number[] | null;
		retry_delay_seconds?: number;
	} = { retry_delay: 0, retry_delay_seconds: 0 },
): RunGraphEvent {
	const timestamp = new Date(startTime.getTime() + seconds * 1000);
	return {
		id,
		event: `prefect.task-run.${state}`,
		occurred: timestamp,
		received: timestamp,
		resource: { "prefect.resource.id": `prefect.task-run.${taskRunId}` },
		payload: {
			task_run: {
				run_count: runCount,
				empirical_policy: empiricalPolicy,
			},
		},
		related: [],
	};
}

describe("getNodeBarWidth", () => {
	it("uses the minimum width for pending task runs without an end time", () => {
		const width = getNodeBarWidth(
			createNode({
				state_type: "PENDING",
				end_time: null,
			}),
			borderRadius,
			columnSize,
			true,
			now,
		);

		expect(width).toBe(borderRadius * 2);
	});

	it("uses now for running task runs without an end time", () => {
		const width = getNodeBarWidth(
			createNode({
				state_type: "RUNNING",
				end_time: null,
			}),
			borderRadius,
			columnSize,
			true,
			now,
		);

		expect(width).toBe(100);
	});

	it("uses now for pending flow runs without an end time", () => {
		const width = getNodeBarWidth(
			createNode({
				kind: "flow-run",
				state_type: "PENDING",
				end_time: null,
			}),
			borderRadius,
			columnSize,
			true,
			now,
		);

		expect(width).toBe(100);
	});

	it("uses the completed duration for terminal task runs", () => {
		const width = getNodeBarWidth(
			createNode(),
			borderRadius,
			columnSize,
			true,
			now,
		);

		expect(width).toBe(20);
	});

	it("uses a full column outside duration layouts", () => {
		const width = getNodeBarWidth(
			createNode({
				state_type: "PENDING",
				end_time: null,
			}),
			borderRadius,
			columnSize,
			false,
			now,
		);

		expect(width).toBe(columnSize);
	});
});

describe("getNodeBarSegments", () => {
	const state = (
		id: string,
		type: RunGraphNode["state_type"],
		name: string,
		seconds: number,
	) => ({
		id,
		type,
		name,
		timestamp: new Date(startTime.getTime() + seconds * 1000),
	});

	it("shows failed attempts and the wait before a successful retry", () => {
		const node = createNode({
			end_time: new Date(startTime.getTime() + 40_000),
			task_run_states: [
				state("running-1", "RUNNING", "Running", 0),
				state("awaiting-retry", "SCHEDULED", "AwaitingRetry", 10),
				state("retrying", "RUNNING", "Retrying", 30),
				state("completed", "COMPLETED", "Completed", 40),
			],
		});

		expect(getNodeBarSegments(node, now)).toEqual([
			{
				kind: "attempt",
				start_time: startTime,
				end_time: new Date(startTime.getTime() + 10_000),
				state_type: "FAILED",
			},
			{
				kind: "waiting",
				start_time: new Date(startTime.getTime() + 10_000),
				end_time: new Date(startTime.getTime() + 30_000),
				state_type: "PENDING",
			},
			{
				kind: "attempt",
				start_time: new Date(startTime.getTime() + 30_000),
				end_time: new Date(startTime.getTime() + 40_000),
				state_type: "COMPLETED",
			},
		]);
	});

	it("shows the current wait while a retry is scheduled", () => {
		const node = createNode({
			state_type: "SCHEDULED",
			end_time: null,
			task_run_states: [
				state("running-1", "RUNNING", "Running", 0),
				state("awaiting-retry", "SCHEDULED", "AwaitingRetry", 5),
			],
		});

		expect(getNodeBarSegments(node, new Date(startTime.getTime() + 10_000))).toEqual([
			{
				kind: "attempt",
				start_time: startTime,
				end_time: new Date(startTime.getTime() + 5_000),
				state_type: "FAILED",
			},
			{
				kind: "waiting",
				start_time: new Date(startTime.getTime() + 5_000),
				end_time: new Date(startTime.getTime() + 10_000),
				state_type: "PENDING",
			},
		]);
	});

	it.each([
		{ name: "Cancelled", type: "CANCELLED" as const },
		{ name: "Crashed", type: "CRASHED" as const },
	])("shows the final wait when a retry is $name", ({ name, type }) => {
		const endTime = new Date(startTime.getTime() + 30_000);
		const node = createNode({
			state_type: type,
			end_time: endTime,
			task_run_states: [
				state("running", "RUNNING", "Running", 0),
				state("awaiting-retry", "SCHEDULED", "AwaitingRetry", 5),
				state("terminal", type, name, 30),
			],
		});

		expect(getNodeBarSegments(node, now)).toEqual([
			{
				kind: "attempt",
				start_time: startTime,
				end_time: new Date(startTime.getTime() + 5_000),
				state_type: "FAILED",
			},
			{
				kind: "waiting",
				start_time: new Date(startTime.getTime() + 5_000),
				end_time: endTime,
				state_type: "PENDING",
			},
		]);
	});

	it("does not add a wait bar for an immediate retry", () => {
		const node = createNode({
			end_time: new Date(startTime.getTime() + 20_000),
			task_run_states: [
				state("running-1", "RUNNING", "Running", 0),
				state("retrying", "RUNNING", "Retrying", 10),
				state("completed", "COMPLETED", "Completed", 20),
			],
		});

		expect(getNodeBarSegments(node, now)).toEqual([
			{
				kind: "attempt",
				start_time: startTime,
				end_time: new Date(startTime.getTime() + 10_000),
				state_type: "FAILED",
			},
			{
				kind: "attempt",
				start_time: new Date(startTime.getTime() + 10_000),
				end_time: new Date(startTime.getTime() + 20_000),
				state_type: "COMPLETED",
			},
		]);
	});

	it("leaves nodes without retry history on the existing single-bar path", () => {
		expect(getNodeBarSegments(createNode(), now)).toEqual([]);
		expect(
			getNodeBarSegments(createNode({ kind: "flow-run" }), now),
		).toEqual([]);
	});

	it("keeps an attempt when its retry transitions share a millisecond", () => {
		const node = createNode({
			end_time: new Date(startTime.getTime() + 2_000),
			task_run_states: [
				state("running", "RUNNING", "Running", 0),
				state("awaiting-retry", "SCHEDULED", "AwaitingRetry", 0),
				state("retrying", "RUNNING", "Retrying", 0),
				state("completed", "COMPLETED", "Completed", 2),
			],
		});
		const segments = getNodeBarSegments(node, now);

		expect(segments).toEqual([
			{
				kind: "attempt",
				start_time: startTime,
				end_time: startTime,
				state_type: "FAILED",
			},
			{
				kind: "attempt",
				start_time: startTime,
				end_time: new Date(startTime.getTime() + 2_000),
				state_type: "COMPLETED",
			},
		]);
		expect(getNodeBarSegmentWidth(segments[0], columnSize, borderRadius)).toBe(
			borderRadius,
		);
	});
});

describe("mapTaskRunRetryEventsToStates", () => {
	it("uses retry events with the graph node's start and end times", () => {
		const node = createNode();

		expect(
			mapTaskRunRetryEventsToStates(node, [
				retryEvent("awaiting-retry", "AwaitingRetry", 1, 1, undefined, {
					retry_delay: 5,
				}),
				retryEvent("retrying", "Retrying", 2, 2, undefined, {
					retry_delay: 5,
				}),
			]),
		).toEqual([
			{
				id: "retry-timeline-start-task-run-id",
				timestamp: startTime,
				type: "RUNNING",
				name: "Running",
			},
			{
				id: "awaiting-retry",
				timestamp: new Date(startTime.getTime() + 1000),
				type: "SCHEDULED",
				name: "AwaitingRetry",
			},
			{
				id: "retrying",
				timestamp: new Date(startTime.getTime() + 2000),
				type: "RUNNING",
				name: "Retrying",
			},
			{
				id: "retry-timeline-end-task-run-id",
				timestamp: node.end_time,
				type: "COMPLETED",
				name: "COMPLETED",
			},
		]);
	});

	it("accepts consecutive Retrying events for retries without a delay", () => {
		const node = createNode({
			end_time: new Date(startTime.getTime() + 3_000),
		});
		const events = [
			retryEvent("retrying-1", "Retrying", 1, 2),
			retryEvent("retrying-2", "Retrying", 2, 3),
		];
		const states = mapTaskRunRetryEventsToStates(node, events);

		expect(states?.map(({ name }) => name)).toEqual([
			"Running",
			"Retrying",
			"Retrying",
			"COMPLETED",
		]);
		expect(
			getNodeBarSegments({ ...node, task_run_states: states }, now).map(
				({ state_type }) => state_type,
			),
		).toEqual(["FAILED", "FAILED", "COMPLETED"]);
	});

	it("falls back when retry event history is incomplete", () => {
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("awaiting-retry", "AwaitingRetry", 1, 1, undefined, {
					retry_delay: 5,
				}),
			]),
		).toBeUndefined();
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("awaiting-retry", "AwaitingRetry", 1, 1, undefined, {
					retry_delay: 5,
				}),
				retryEvent("retrying", "Retrying", 2, 3, undefined, {
					retry_delay: 5,
				}),
			]),
		).toBeUndefined();
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("retrying", "Retrying", 2, 2, undefined, {
					retry_delay: 5,
				}),
			]),
		).toBeUndefined();
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("retrying", "Retrying", 2, 2, undefined, {
					retry_delay_seconds: 5,
				}),
			]),
		).toBeUndefined();
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("retrying", "Retrying", 2, 2, undefined, {
					retry_delay: [0],
				}),
			]),
		).toBeUndefined();
		expect(
			mapTaskRunRetryEventsToStates(createNode(), [
				retryEvent("retrying", "Retrying", 2, 2, undefined, {}),
			]),
		).toBeUndefined();
	});

	it("applies retry events to task runs in nested graphs", () => {
		const nestedTask = createNode({ id: "nested-task" });
		const nestedTaskRunGraphs = new Map<string, RunGraphData>();
		const nestedGraph: RunGraphData = {
			root_node_ids: ["nested-task"],
			start_time: startTime,
			end_time: nestedTask.end_time,
			nodes: new Map([[nestedTask.id, nestedTask]]),
			nested_task_run_graphs: nestedTaskRunGraphs,
		};
		nestedTaskRunGraphs.set("parent-task", nestedGraph);
		const graph: RunGraphData = {
			root_node_ids: ["parent-task"],
			start_time: startTime,
			end_time: nestedTask.end_time,
			nodes: new Map([["parent-task", createNode({ id: "parent-task" })]]),
			nested_task_run_graphs: nestedTaskRunGraphs,
		};

		applyTaskRunRetryEventsToGraph(graph, indexTaskRunRetryEventsByResourceId([
			retryEvent("nested-retrying", "Retrying", 1, 2, "nested-task"),
		]));

		expect(nestedTask.task_run_states?.map(({ name }) => name)).toEqual([
			"Running",
			"Retrying",
			"COMPLETED",
		]);
	});

	it("iterates a shared nested graph map only once", () => {
		const nestedTaskRunGraphs = new Map<string, RunGraphData>();
		const firstNestedGraph: RunGraphData = {
			root_node_ids: ["nested-task-1"],
			start_time: startTime,
			end_time: null,
			nodes: new Map([
				["nested-task-1", createNode({ id: "nested-task-1" })],
			]),
			nested_task_run_graphs: nestedTaskRunGraphs,
		};
		const secondNestedGraph: RunGraphData = {
			root_node_ids: ["nested-task-2"],
			start_time: startTime,
			end_time: null,
			nodes: new Map([
				["nested-task-2", createNode({ id: "nested-task-2" })],
			]),
			nested_task_run_graphs: nestedTaskRunGraphs,
		};
		nestedTaskRunGraphs.set("parent-task-1", firstNestedGraph);
		nestedTaskRunGraphs.set("parent-task-2", secondNestedGraph);

		let mapIterations = 0;
		const values = nestedTaskRunGraphs.values.bind(nestedTaskRunGraphs);
		nestedTaskRunGraphs.values = () => {
			mapIterations += 1;
			return values();
		};

		const graph: RunGraphData = {
			root_node_ids: ["parent-task-1", "parent-task-2"],
			start_time: startTime,
			end_time: null,
			nodes: new Map([
				["parent-task-1", createNode({ id: "parent-task-1" })],
				["parent-task-2", createNode({ id: "parent-task-2" })],
			]),
			nested_task_run_graphs: nestedTaskRunGraphs,
		};

		applyTaskRunRetryEventsToGraph(graph, new Map());

		expect(mapIterations).toBe(1);
	});
});

describe("indexTaskRunRetryEventsByResourceId", () => {
	it("groups retry events by task-run resource and ignores other events", () => {
		const firstRetry = retryEvent(
			"awaiting-retry",
			"AwaitingRetry",
			1,
			1,
			"task-run-a",
			{ retry_delay: 5 },
		);
		const secondRetry = retryEvent(
			"retrying",
			"Retrying",
			2,
			2,
			"task-run-a",
			{ retry_delay: 5 },
		);
		const otherTaskRetry = retryEvent(
			"other-task-retrying",
			"Retrying",
			2,
			2,
			"task-run-b",
		);
		const flowRunEvent = {
			...otherTaskRetry,
			event: "prefect.flow-run.Completed",
			resource: { "prefect.resource.id": "prefect.flow-run-id" },
		};

		const eventsByResourceId = indexTaskRunRetryEventsByResourceId([
			firstRetry,
			flowRunEvent,
			otherTaskRetry,
			secondRetry,
		]);

		expect(eventsByResourceId.get("prefect.task-run.task-run-a")).toEqual([
			firstRetry,
			secondRetry,
		]);
		expect(eventsByResourceId.get("prefect.task-run.task-run-b")).toEqual([
			otherTaskRetry,
		]);
		expect(eventsByResourceId.has("prefect.flow-run-id")).toBe(false);
	});
});
