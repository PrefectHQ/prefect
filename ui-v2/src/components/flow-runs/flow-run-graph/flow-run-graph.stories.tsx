import { TooltipProvider } from "@radix-ui/react-tooltip";
import type { Meta, StoryObj } from "@storybook/react";
import { buildApiUrl } from "@tests/utils/handlers";
import { HttpResponse, http } from "msw";
import type { ComponentProps } from "react";
import type { components } from "@/api/prefect";
import { reactQueryDecorator, routerDecorator } from "@/storybook/utils";
import DemoData from "./demo-data.json";
import DemoEvents from "./demo-events.json";
import { FlowRunGraph } from "./flow-run-graph";
import PendingDownstreamData from "./pending-downstream-data.json";

const retryGraphData: components["schemas"]["Graph"] = {
	start_time: "2023-09-27T15:50:39.425118+00:00",
	end_time: "2023-09-27T15:51:08.999871+00:00",
	root_node_ids: ["retry-task", "immediate-retries", "instant-final-attempt"],
	nodes: [
		[
			"retry-task",
			{
				kind: "task-run",
				id: "retry-task",
				label: "retrying_task",
				state_type: "COMPLETED",
				start_time: "2023-09-27T15:50:40.038379+00:00",
				end_time: "2023-09-27T15:51:08.000000+00:00",
				parents: [],
				children: [],
				encapsulating: [],
				artifacts: [],
			},
		],
		[
			"immediate-retries",
			{
				kind: "task-run",
				id: "immediate-retries",
				label: "immediate_retries",
				state_type: "FAILED",
				start_time: "2023-09-27T15:50:40.000000+00:00",
				end_time: "2023-09-27T15:50:52.000000+00:00",
				parents: [],
				children: [],
				encapsulating: [],
				artifacts: [],
			},
		],
		[
			"instant-final-attempt",
			{
				kind: "task-run",
				id: "instant-final-attempt",
				label: "instant_final_attempt",
				state_type: "COMPLETED",
				start_time: "2023-09-27T15:50:54.000000+00:00",
				end_time: "2023-09-27T15:50:56.000000+00:00",
				parents: [],
				children: [],
				encapsulating: [],
				artifacts: [],
			},
		],
	],
	artifacts: [],
	states: [],
};

function createRetryEvent(
	id: string,
	taskRunId: string,
	state: "AwaitingRetry" | "Retrying",
	occurred: string,
	runCount: number,
): components["schemas"]["ReceivedEvent"] {
	return {
		id,
		occurred,
		event: `prefect.task-run.${state}`,
		resource: {
			"prefect.resource.id": `prefect.task-run.${taskRunId}`,
			"prefect.resource.role": "task-run",
		},
		related: [
			{
				"prefect.resource.id": "prefect.flow-run.foo",
				"prefect.resource.role": "flow-run",
			},
		],
		payload: { task_run: { run_count: runCount } },
		received: occurred,
	};
}

const retryEvents: components["schemas"]["ReceivedEvent"][] = [
	createRetryEvent(
		"retry-task-awaiting",
		"retry-task",
		"AwaitingRetry",
		"2023-09-27T15:50:43.000000+00:00",
		1,
	),
	createRetryEvent(
		"retry-task-retrying",
		"retry-task",
		"Retrying",
		"2023-09-27T15:50:51.000000+00:00",
		2,
	),
	createRetryEvent(
		"immediate-awaiting-1",
		"immediate-retries",
		"AwaitingRetry",
		"2023-09-27T15:50:43.000000+00:00",
		1,
	),
	createRetryEvent(
		"immediate-retrying-1",
		"immediate-retries",
		"Retrying",
		"2023-09-27T15:50:43.000001+00:00",
		2,
	),
	createRetryEvent(
		"immediate-awaiting-2",
		"immediate-retries",
		"AwaitingRetry",
		"2023-09-27T15:50:46.000000+00:00",
		2,
	),
	createRetryEvent(
		"immediate-retrying-2",
		"immediate-retries",
		"Retrying",
		"2023-09-27T15:50:46.000001+00:00",
		3,
	),
	createRetryEvent(
		"immediate-awaiting-3",
		"immediate-retries",
		"AwaitingRetry",
		"2023-09-27T15:50:49.000000+00:00",
		3,
	),
	createRetryEvent(
		"immediate-retrying-3",
		"immediate-retries",
		"Retrying",
		"2023-09-27T15:50:49.000001+00:00",
		4,
	),
	createRetryEvent(
		"immediate-awaiting-4",
		"immediate-retries",
		"AwaitingRetry",
		"2023-09-27T15:50:52.000000+00:00",
		4,
	),
	createRetryEvent(
		"instant-awaiting",
		"instant-final-attempt",
		"AwaitingRetry",
		"2023-09-27T15:50:55.000000+00:00",
		1,
	),
	createRetryEvent(
		"instant-retrying",
		"instant-final-attempt",
		"Retrying",
		"2023-09-27T15:50:56.000000+00:00",
		2,
	),
];

function eventsHandler(
	retryEvents: components["schemas"]["ReceivedEvent"][] = [],
) {
	return http.post(buildApiUrl("/events/filter"), async ({ request }) => {
		const { filter } =
			(await request.json()) as components["schemas"]["Body_read_events"];
		if (
			filter?.event?.name?.some((name) => name.startsWith("prefect.task-run."))
		) {
			return HttpResponse.json({
				events: retryEvents,
				total: retryEvents.length,
				next_page: null,
			});
		}
		return HttpResponse.json(DemoEvents);
	});
}

function Wrapper(props: ComponentProps<typeof FlowRunGraph>) {
	return (
		<TooltipProvider>
			<FlowRunGraph {...props} />
		</TooltipProvider>
	);
}

const meta = {
	component: Wrapper,
	title: "Components/FlowRuns/FlowRunGraph",
	decorators: [reactQueryDecorator, routerDecorator],
	parameters: {
		msw: {
			handlers: [
				http.get(buildApiUrl("/flow_runs/foo/graph-v2"), () => {
					return HttpResponse.json(DemoData);
				}),
				eventsHandler(),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(5);
				}),
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(0);
				}),
			],
		},
	},
} satisfies Meta<typeof Wrapper>;

export default meta;

type Story = StoryObj<typeof meta>;

export const Default: Story = {
	args: {
		flowRunId: "foo",
	},
};

export const TaskRetryTimeline: Story = {
	args: {
		flowRunId: "foo",
	},
	parameters: {
		msw: {
			handlers: [
				http.get(buildApiUrl("/flow_runs/foo/graph-v2"), () => {
					return HttpResponse.json(retryGraphData);
				}),
				eventsHandler(retryEvents),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(3);
				}),
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(0);
				}),
			],
		},
	},
};

export const EmptyStateTerminal: Story = {
	args: {
		flowRunId: "foo",
		stateType: "COMPLETED",
	},
	parameters: {
		msw: {
			handlers: [
				http.get(buildApiUrl("/flow_runs/foo/graph-v2"), () => {
					return HttpResponse.json(DemoData);
				}),
				http.post(buildApiUrl("/events/filter"), () => {
					return HttpResponse.json(DemoEvents);
				}),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(0);
				}),
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(0);
				}),
			],
		},
	},
};

export const EmptyStateNonTerminal: Story = {
	args: {
		flowRunId: "foo",
		stateType: "RUNNING",
	},
	parameters: {
		msw: {
			handlers: [
				http.get(buildApiUrl("/flow_runs/foo/graph-v2"), () => {
					return HttpResponse.json(DemoData);
				}),
				http.post(buildApiUrl("/events/filter"), () => {
					return HttpResponse.json(DemoEvents);
				}),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(0);
				}),
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(0);
				}),
			],
		},
	},
};

export const FailedUpstreamPendingDownstream: Story = {
	args: {
		flowRunId: "foo",
		stateType: "FAILED",
	},
	parameters: {
		msw: {
			handlers: [
				http.get(buildApiUrl("/flow_runs/foo/graph-v2"), () => {
					return HttpResponse.json(PendingDownstreamData);
				}),
				http.post(buildApiUrl("/events/filter"), () => {
					return HttpResponse.json({ events: [] });
				}),
				http.post(buildApiUrl("/task_runs/count"), () => {
					return HttpResponse.json(2);
				}),
				http.post(buildApiUrl("/flow_runs/count"), () => {
					return HttpResponse.json(0);
				}),
			],
		},
	},
};
