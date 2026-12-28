import { parseISO } from "date-fns";
import type { components } from "@/api/prefect";
import { getQueryService } from "@/api/service";
import type {
	EventRelatedResource,
	RunGraphArtifact,
	RunGraphData,
	RunGraphEvent,
	RunGraphEventResource,
	RunGraphFetchEventsContext,
	RunGraphNode,
	RunGraphStateEvent,
} from "@/graphs";
import { TASK_RUN_RETRY_EVENT_NAMES } from "@/graphs/models/event";

/**
 * Fetches the graph data for a flow run.
 * @param id - The ID of the flow run.
 * @returns The graph data for the flow run.
 */
export async function fetchFlowRunGraph(id: string): Promise<RunGraphData> {
	const { data } = await (await getQueryService()).GET(
		"/flow_runs/{id}/graph-v2",
		{
			params: { path: { id } },
		},
	);

	if (!data) {
		throw new Error("No data returned from API");
	}

	return mapApiResponseToRunGraphData(data as GraphResponse);
}

/**
 * Fetches events for a flow run.
 * @param since - The start date of the events to fetch.
 * @param until - The end date of the events to fetch.
 * @param nodeId - The flowRunId of the node to fetch events for.
 * @returns The events for the flow run.
 */
export async function fetchFlowRunEvents({
	since,
	until,
	nodeId,
}: RunGraphFetchEventsContext): Promise<RunGraphEvent[]> {
	const service = await getQueryService();
	const [flowRunEventsResponse, retryEventsResponse] = await Promise.allSettled(
		[
			service.POST("/events/filter", {
				body: {
					filter: {
						any_resource: {
							id: [`prefect.flow-run.${nodeId}`],
						},
						event: {
							exclude_prefix: ["prefect.log.write", "prefect.task-run."],
						},
						occurred: {
							since: since.toISOString(),
							until: until.toISOString(),
						},
						order: "ASC",
					},
					limit: 50,
				},
			}),
			fetchFlowRunRetryEvents({ nodeId, since, until }),
		],
	);

	if (flowRunEventsResponse.status === "rejected") {
		throw flowRunEventsResponse.reason;
	}
	const { data } = flowRunEventsResponse.value;
	if (!data) {
		throw new Error("No data returned from API");
	}

	const flowRunEvents = mapApiResponseToRunGraphEvents(data);
	const retryEvents =
		retryEventsResponse.status === "fulfilled" ? retryEventsResponse.value : [];
	return [...flowRunEvents, ...retryEvents];
}

async function fetchFlowRunRetryEvents({
	nodeId,
	since,
	until,
}: RunGraphFetchEventsContext): Promise<RunGraphEvent[]> {
	const service = await getQueryService();
	const firstPage = await service.POST("/events/filter", {
		body: {
			filter: {
				related: {
					id: [`prefect.flow-run.${nodeId}`],
					role: ["flow-run"],
				},
				resource: {
					id_prefix: ["prefect.task-run."],
					distinct: false,
				},
				event: {
					name: [...TASK_RUN_RETRY_EVENT_NAMES],
				},
				occurred: {
					since: since.toISOString(),
					until: until.toISOString(),
				},
				order: "ASC",
			},
			limit: 50,
		},
	});

	if (!firstPage.data) {
		throw new Error("No retry events returned from API");
	}

	const events = [...firstPage.data.events];
	let nextPage = firstPage.data.next_page;
	while (nextPage) {
		const pageToken = new URL(nextPage).searchParams.get("page-token");
		if (!pageToken) {
			throw new Error("Missing page token for retry events");
		}

		const page = await service.GET("/events/filter/next", {
			params: { query: { "page-token": pageToken } },
		});
		if (!page.data) {
			throw new Error("No retry events returned from API");
		}

		events.push(...page.data.events);
		nextPage = page.data.next_page;
	}

	if (events.length !== firstPage.data.total) {
		throw new Error("Incomplete retry event history");
	}

	return mapApiResponseToRunGraphEvents({
		events,
		total: firstPage.data.total,
		next_page: null,
	});
}

type GraphResponse = components["schemas"]["Graph"];
type GraphResponseNode = GraphResponse["nodes"][number];
type GraphResponseArtifact = GraphResponse["artifacts"][number];
type GraphResponseState = NonNullable<GraphResponse["states"]>[number];
type EventsResponse = components["schemas"]["EventPage"];

function createRunGraphDataForNode(
	node: RunGraphNode,
	nestedTaskRunGraphs: Map<string, RunGraphData>,
): RunGraphData {
	return {
		root_node_ids: [],
		start_time: node.start_time,
		end_time: node.end_time,
		nodes: new Map(),
		nested_task_run_graphs: nestedTaskRunGraphs,
	};
}

function reconcileGraphEdgesAndRoots(
	nodes: Map<string, RunGraphNode>,
	originalRootIds: Set<string>,
): string[] {
	const rootNodeIds: string[] = [];

	for (const [nodeId, node] of nodes) {
		const hadParents = node.parents.length > 0;
		node.parents = node.parents.filter((parent) => nodes.has(parent.id));
		node.children = node.children.filter((child) => nodes.has(child.id));

		if (
			originalRootIds.has(nodeId) ||
			(hadParents && node.parents.length === 0)
		) {
			rootNodeIds.push(nodeId);
		}
	}

	return rootNodeIds;
}

function mapApiResponseToRunGraphData(response: GraphResponse): RunGraphData {
	if (!response.start_time) {
		throw new Error("Start time is required");
	}

	const nodes = new Map(response.nodes.map((node) => mapNode(node)));
	const nestedTaskRunGraphs = new Map<string, RunGraphData>();
	const rootNodeIdSet = new Set(response.root_node_ids);
	const movedNodeIds = new Set<string>();

	for (const [nodeId, rawNode] of response.nodes) {
		if (rawNode.encapsulating?.length !== 1) {
			continue;
		}

		const parentRunId = rawNode.encapsulating[0].id;
		const parentNode = nodes.get(parentRunId);
		const node = nodes.get(nodeId);

		if (!parentNode || !node || parentRunId === nodeId) {
			continue;
		}

		const parentRunGraph =
			nestedTaskRunGraphs.get(parentRunId) ??
			createRunGraphDataForNode(parentNode, nestedTaskRunGraphs);

		parentRunGraph.nodes.set(nodeId, node);
		nestedTaskRunGraphs.set(parentRunId, parentRunGraph);
		movedNodeIds.add(nodeId);
	}

	for (const nodeId of movedNodeIds) {
		nodes.delete(nodeId);
	}

	let rootNodeIds = response.root_node_ids;

	if (movedNodeIds.size > 0) {
		rootNodeIds = reconcileGraphEdgesAndRoots(nodes, rootNodeIdSet);

		for (const nestedGraph of nestedTaskRunGraphs.values()) {
			nestedGraph.root_node_ids = reconcileGraphEdgesAndRoots(
				nestedGraph.nodes,
				rootNodeIdSet,
			);
		}
	}

	return {
		root_node_ids: rootNodeIds,
		start_time: parseISO(response.start_time),
		end_time: response.end_time ? parseISO(response.end_time) : null,
		nodes,
		states: response.states?.map(mapState) ?? [],
		nested_task_run_graphs: nestedTaskRunGraphs,
	};
}

export function mapApiResponseToRunGraphEvents(
	response: EventsResponse,
): RunGraphEvent[] {
	return response.events.map((event) => {
		if (!event.received) {
			throw new Error("Received is required");
		}

		const runGraphEvent: RunGraphEvent = {
			id: event.id,
			received: parseISO(event.received),
			occurred: parseISO(event.occurred),
			event: event.event,
			resource: event.resource as RunGraphEventResource,
			payload: event.payload,
			related: (event.related ?? []) as EventRelatedResource[],
		};

		return runGraphEvent;
	});
}

function mapNode([id, node]: GraphResponseNode): [string, RunGraphNode] {
	if (!node.start_time) {
		throw new Error("Start time is required");
	}

	return [
		id,
		{
			kind: node.kind,
			id: node.id,
			label: node.label,
			state_type: node.state_type,
			start_time: parseISO(node.start_time),
			end_time: node.end_time ? parseISO(node.end_time) : null,
			parents: node.parents,
			children: node.children,
			artifacts: node.artifacts.map(mapArtifact),
		},
	];
}

function mapState(state: GraphResponseState): RunGraphStateEvent {
	return {
		id: state.id,
		timestamp: parseISO(state.timestamp),
		type: state.type,
		name: state.name,
	};
}

function mapArtifact(artifact: GraphResponseArtifact): RunGraphArtifact {
	if (!artifact.type) {
		throw new Error("Artifact type is required");
	}

	if (artifact.type === "progress" && typeof artifact.data === "number") {
		return {
			id: artifact.id,
			created: parseISO(artifact.created),
			key: artifact.key ?? undefined,
			type: artifact.type,
			data: artifact.data,
		};
	}

	return {
		id: artifact.id,
		created: parseISO(artifact.created),
		key: artifact.key ?? undefined,
		type: artifact.type as Exclude<RunGraphArtifact["type"], "progress">,
	};
}
