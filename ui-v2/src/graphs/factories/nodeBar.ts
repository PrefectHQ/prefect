import { differenceInMilliseconds } from "date-fns";
import { millisecondsInSecond } from "date-fns/constants";
import { Container } from "pixi.js";
import { barFactory } from "@/graphs/factories/bar";
import { selectedBorderFactory } from "@/graphs/factories/selectedBorder";
import { isTaskRunRetryEvent, type RunGraphEvent } from "@/graphs/models/event";
import type { RunGraphData, RunGraphNode } from "@/graphs/models/RunGraph";
import type { RunGraphStateEvent, StateType } from "@/graphs/models/states";
import { isSelected } from "@/graphs/objects/selection";
import {
	getHorizontalColumnSize,
	layout,
	waitForSettings,
} from "@/graphs/objects/settings";
import { waitForStyles } from "@/graphs/objects/styles";

export function mapTaskRunRetryEventsToStates(
	node: RunGraphNode,
	events: RunGraphEvent[],
): RunGraphStateEvent[] | undefined {
	if (node.kind !== "task-run") {
		return undefined;
	}

	const resourceId = `prefect.task-run.${node.id}`;
	const retryEvents = events.filter(
		(event) =>
			isTaskRunRetryEvent(event) &&
			event.resource["prefect.resource.id"] === resourceId,
	);
	if (retryEvents.length === 0) {
		return undefined;
	}

	const retryStates: RunGraphStateEvent[] = [];
	let awaitingRetry: RunGraphEvent | undefined;
	let retryCount = 0;
	for (const event of retryEvents) {
		if (
			event.occurred < node.start_time ||
			(node.end_time && event.occurred > node.end_time)
		) {
			return undefined;
		}

		const runCount = getTaskRunEventRunCount(event);
		if (runCount === undefined) {
			return undefined;
		}

		if (event.event === "prefect.task-run.AwaitingRetry") {
			if (awaitingRetry || runCount !== retryCount + 1) {
				return undefined;
			}
			awaitingRetry = event;
			retryStates.push({
				id: event.id,
				timestamp: event.occurred,
				type: "SCHEDULED",
				name: "AwaitingRetry",
			});
		} else {
			if (runCount !== retryCount + 2) {
				return undefined;
			}
			if (!awaitingRetry && hasTaskRunEventRetryDelay(event) !== false) {
				return undefined;
			}
			awaitingRetry = undefined;
			retryCount += 1;
			retryStates.push({
				id: event.id,
				timestamp: event.occurred,
				type: "RUNNING",
				name: "Retrying",
			});
		}
	}

	if (
		awaitingRetry &&
		node.state_type !== "SCHEDULED" &&
		!((node.state_type === "CANCELLED" || node.state_type === "CRASHED") &&
			node.end_time) &&
		!(node.end_time?.getTime() === awaitingRetry.occurred.getTime())
	) {
		return undefined;
	}

	return [
		{
			id: `retry-timeline-start-${node.id}`,
			timestamp: node.start_time,
			type: "RUNNING",
			name: "Running",
		},
		...retryStates,
		...(node.end_time
			? [
					{
						id: `retry-timeline-end-${node.id}`,
						timestamp: node.end_time,
						type: node.state_type,
						name: node.state_type,
					},
				]
			: []),
	];
}

function getTaskRunEventRunCount(event: RunGraphEvent): number | undefined {
	const runCount = getTaskRunEventPayload(event)?.run_count;
	return typeof runCount === "number" ? runCount : undefined;
}

function hasTaskRunEventRetryDelay(event: RunGraphEvent): boolean | undefined {
	const policy = getTaskRunEventPayload(event)?.empirical_policy;
	if (!isRecord(policy)) {
		return undefined;
	}

	const retryDelay = policy.retry_delay;
	if (typeof retryDelay === "number") {
		return retryDelay !== 0;
	}
	if (Array.isArray(retryDelay)) {
		return retryDelay.length > 0;
	}
	if (retryDelay !== undefined && retryDelay !== null) {
		return undefined;
	}

	const legacyRetryDelay = policy.retry_delay_seconds;
	return typeof legacyRetryDelay === "number"
		? legacyRetryDelay !== 0
		: undefined;
}

function getTaskRunEventPayload(
	event: RunGraphEvent,
): Record<string, unknown> | undefined {
	if (!isRecord(event.payload)) {
		return undefined;
	}

	const taskRun = event.payload.task_run;
	return isRecord(taskRun) ? taskRun : undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
	return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function indexTaskRunRetryEventsByResourceId(
	events: RunGraphEvent[],
): Map<string, RunGraphEvent[]> {
	const eventsByResourceId = new Map<string, RunGraphEvent[]>();
	for (const event of events) {
		if (!isTaskRunRetryEvent(event)) {
			continue;
		}

		const resourceId = event.resource["prefect.resource.id"];
		const resourceEvents = eventsByResourceId.get(resourceId);
		if (resourceEvents) {
			resourceEvents.push(event);
		} else {
			eventsByResourceId.set(resourceId, [event]);
		}
	}
	return eventsByResourceId;
}

/** Applies retry events to task-run nodes throughout the nested graph hierarchy. */
export function applyTaskRunRetryEventsToGraph(
	data: RunGraphData,
	eventsByResourceId: ReadonlyMap<string, RunGraphEvent[]>,
): void {
	const visited = new Set<RunGraphData>();
	const visitedNestedGraphMaps = new Set<ReadonlyMap<string, RunGraphData>>();
	const applyToGraph = (graph: RunGraphData): void => {
		if (visited.has(graph)) {
			return;
		}
		visited.add(graph);

		for (const node of graph.nodes.values()) {
			if (node.kind === "task-run") {
				const retryEvents = eventsByResourceId.get(
					`prefect.task-run.${node.id}`,
				);
				node.task_run_states = retryEvents
					? mapTaskRunRetryEventsToStates(node, retryEvents)
					: undefined;
			}
		}
		const nestedGraphs = graph.nested_task_run_graphs;
		if (!nestedGraphs || visitedNestedGraphMaps.has(nestedGraphs)) {
			return;
		}
		visitedNestedGraphMaps.add(nestedGraphs);
		for (const nestedGraph of nestedGraphs.values()) {
			applyToGraph(nestedGraph);
		}
	};

	applyToGraph(data);
}

// eslint-disable-next-line @typescript-eslint/explicit-function-return-type
export async function nodeBarFactory() {
	const styles = await waitForStyles();
	const settings = await waitForSettings();
	const container = new Container();
	const barsContainer = new Container();
	barsContainer.sortableChildren = true;
	const firstSegmentBar = await barFactory();
	const segmentBars: Array<Awaited<ReturnType<typeof barFactory>>> = [
		firstSegmentBar,
	];
	const attemptBoundaryBars: Array<Awaited<ReturnType<typeof barFactory>>> = [];
	barsContainer.addChild(firstSegmentBar.element);
	const { element: border, render: renderBorder } =
		await selectedBorderFactory();

	container.addChild(barsContainer);
	container.addChild(border);

	async function getSegmentBar(index: number) {
		let segmentBar = segmentBars[index];
		if (!segmentBar) {
			segmentBar = await barFactory();
			segmentBars[index] = segmentBar;
			barsContainer.addChild(segmentBar.element);
		}
		return segmentBar;
	}

	async function getAttemptBoundaryBar(index: number) {
		let boundaryBar = attemptBoundaryBars[index];
		if (!boundaryBar) {
			boundaryBar = await barFactory();
			attemptBoundaryBars[index] = boundaryBar;
			barsContainer.addChild(boundaryBar.element);
		}
		return boundaryBar;
	}

	async function render(node: RunGraphNode): Promise<Container> {
		const { nodeHeight: height, nodeRadius: radius } = styles;
		const selected = isSelected({ kind: node.kind, id: node.id });
		const columnSize = getHorizontalColumnSize();
		const isDurationLayout = layout.isTemporal() || layout.isLeftAligned();
		const now = new Date();
		const width = getNodeBarWidth(node, radius, columnSize, isDurationLayout, now);

		const capRight = node.state_type !== "RUNNING" || settings.isDependency();
		const segments = isDurationLayout ? getNodeBarSegments(node, now) : [];

		if (segments.length === 0) {
			const { background = "#fff" } = styles.node(node);
			const segmentBar = await getSegmentBar(0);
			segmentBar.element.x = 0;
			segmentBar.element.visible = true;
			await segmentBar.render({
				width,
				height,
				radius,
				background,
				capLeft: true,
				capRight,
			});
			for (const segmentBar of segmentBars.slice(1)) {
				segmentBar.element.visible = false;
			}
			for (const boundaryBar of attemptBoundaryBars) {
				boundaryBar.element.visible = false;
			}
		} else {
			const renderedSegmentXs: number[] = [];
			for (const [index, segment] of segments.entries()) {
				const segmentBar = await getSegmentBar(index);
				const isInstantAttempt =
					segment.kind === "attempt" &&
					segment.start_time.getTime() === segment.end_time.getTime();
				const segmentWidth = getNodeBarSegmentWidth(
					segment,
					columnSize,
					radius,
				);
				const isFinalSegment = index === segments.length - 1;
				const capRightForSegment = isFinalSegment && capRight;
				const capLeft = index === 0 || (isInstantAttempt && !capRightForSegment);
				const capWidth =
					(capLeft ? radius : 0) + (capRightForSegment ? radius : 0);
				const visibleWidth = Math.max(segmentWidth, capWidth);
				const requestedSegmentX =
					(differenceInMilliseconds(segment.start_time, node.start_time) /
						millisecondsInSecond) *
					columnSize;
				const isFinalInstantAttempt = isInstantAttempt && isFinalSegment;
				const segmentOverflowsNode = requestedSegmentX + visibleWidth > width;
				const segmentX =
					isFinalInstantAttempt ||
					(capRightForSegment && segmentOverflowsNode)
						? Math.max(0, width - visibleWidth)
						: isInstantAttempt
							? Math.min(requestedSegmentX, Math.max(0, width - visibleWidth))
							: requestedSegmentX;
				const background =
					segment.kind === "waiting"
						? styles.waiting.background
						: styles.node({ ...node, state_type: segment.state_type })
							.background;

				renderedSegmentXs[index] = segmentX;
				segmentBar.element.x = segmentX;
				segmentBar.element.zIndex = isInstantAttempt ? 1 : 0;
				segmentBar.element.visible = true;
				await segmentBar.render({
					width: segmentWidth,
					height,
					radius,
					background: background ?? "#fff",
					capLeft,
					capRight: capRightForSegment,
				});
			}

			const attemptBoundarySegmentIndices = segments.flatMap((segment, index) => {
				const previousSegment = segments[index - 1];
				if (
					previousSegment?.kind === "attempt" &&
					segment.kind === "attempt" &&
					previousSegment.state_type === segment.state_type &&
					previousSegment.end_time.getTime() === segment.start_time.getTime()
				) {
					return [index];
				}
				return [];
			});

			for (const [index, segmentIndex] of attemptBoundarySegmentIndices.entries()) {
				const boundaryBar = await getAttemptBoundaryBar(index);
				boundaryBar.element.x = renderedSegmentXs[segmentIndex];
				boundaryBar.element.zIndex = 2;
				boundaryBar.element.visible = true;
				await boundaryBar.render({
					width: 2,
					height,
					radius,
					background: styles.waiting.background ?? "#fff",
					capLeft: false,
					capRight: false,
				});
			}

			for (const boundaryBar of attemptBoundaryBars.slice(
				attemptBoundarySegmentIndices.length,
			)) {
				boundaryBar.element.visible = false;
			}

			for (const segmentBar of segmentBars.slice(segments.length)) {
				segmentBar.element.visible = false;
			}
		}

		await Promise.all([
			renderBorder({ selected, width, height }),
		]);

		return barsContainer;
	}

	return {
		element: container,
		render,
	};
}

export type NodeBarSegment = {
	kind: "attempt" | "waiting";
	start_time: Date;
	end_time: Date;
	state_type: StateType;
};

export function getNodeBarSegmentWidth(
	segment: NodeBarSegment,
	columnSize: number,
	borderRadius: number,
): number {
	if (
		segment.kind === "attempt" &&
		segment.start_time.getTime() === segment.end_time.getTime()
	) {
		return borderRadius;
	}

	return (
		(differenceInMilliseconds(segment.end_time, segment.start_time) /
			millisecondsInSecond) *
		columnSize
	);
}

/** Return attempt and waiting intervals when retry history is available. */
export function getNodeBarSegments(
	node: RunGraphNode,
	now = new Date(),
): NodeBarSegment[] {
	if (node.kind !== "task-run") {
		return [];
	}

	const states = [...(node.task_run_states ?? [])].sort(
		(a, b) => a.timestamp.getTime() - b.timestamp.getTime(),
	);
	if (!states.some(({ name }) => name === "AwaitingRetry" || name === "Retrying")) {
		return [];
	}

	const attemptStartIndices = states.flatMap((state, index) =>
		state.type === "RUNNING" &&
		(state.name === "Running" || state.name === "Retrying")
			? [index]
			: [],
	);
	if (attemptStartIndices.length === 0) {
		return [];
	}

	const timelineEnd = node.end_time ?? now;
	const segments: NodeBarSegment[] = [];
	let cursor = node.start_time;
	const addSegment = (
		kind: NodeBarSegment["kind"],
		start_time: Date,
		end_time: Date,
		state_type: StateType,
	) => {
		if (
			end_time > start_time ||
			(kind === "attempt" && end_time.getTime() === start_time.getTime())
		) {
			segments.push({ kind, start_time, end_time, state_type });
		}
	};

	for (const startIndex of attemptStartIndices) {
		const startState = states[startIndex];
		const startTime =
			startState.timestamp < node.start_time ? node.start_time : startState.timestamp;
		if (startTime > cursor) {
			addSegment("waiting", cursor, startTime, "PENDING");
		}

		const endState = states
			.slice(startIndex + 1)
			.find(
				(state) => state.type !== "RUNNING" || state.name === "Retrying",
			);
		const rawEndTime = endState?.timestamp ?? timelineEnd;
		const endTime = rawEndTime > timelineEnd ? timelineEnd : rawEndTime;
		const failedForRetry =
			endState?.name === "AwaitingRetry" || endState?.name === "Retrying";
		addSegment(
			"attempt",
			startTime,
			endTime,
			failedForRetry ? "FAILED" : (endState?.type ?? node.state_type),
		);
		cursor = endTime > cursor ? endTime : cursor;
	}

	const lastAwaitingRetryIndex = states.findLastIndex(
		({ name }) => name === "AwaitingRetry",
	);
	const retryStartedAfterLastAwaitingRetry = attemptStartIndices.some(
		(index) => index > lastAwaitingRetryIndex,
	);
	if (
		lastAwaitingRetryIndex !== -1 &&
		!retryStartedAfterLastAwaitingRetry &&
		timelineEnd > cursor
	) {
		addSegment("waiting", cursor, timelineEnd, "PENDING");
	}

	return segments;
}

export function getNodeBarWidth(
	node: RunGraphNode,
	borderRadius: number,
	columnSize: number,
	isDurationLayout: boolean,
	now = new Date(),
): number {
	if (isDurationLayout) {
		if (isPendingPlaceholderNode(node)) {
			return borderRadius * 2;
		}

		const seconds =
			differenceInMilliseconds(node.end_time ?? now, node.start_time) /
			millisecondsInSecond;
		const width = seconds * columnSize;

		return Math.max(width, borderRadius * 2);
	}

	return columnSize;
}

export function isPendingPlaceholderNode(node: RunGraphNode): boolean {
	return (
		node.kind === "task-run" &&
		node.state_type === "PENDING" &&
		node.end_time === null
	);
}
