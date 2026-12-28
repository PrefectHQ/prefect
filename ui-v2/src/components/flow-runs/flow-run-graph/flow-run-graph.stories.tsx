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
				task_run_states: [
					{
						id: "retry-state-running-1",
						timestamp: "2023-09-27T15:50:40.038379+00:00",
						type: "RUNNING",
						name: "Running",
					},
					{
						id: "retry-state-awaiting",
						timestamp: "2023-09-27T15:50:43.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "retry-state-running-2",
						timestamp: "2023-09-27T15:50:51.000000+00:00",
						type: "RUNNING",
						name: "Retrying",
					},
					{
						id: "retry-state-completed",
						timestamp: "2023-09-27T15:51:08.000000+00:00",
						type: "COMPLETED",
						name: "Completed",
					},
				],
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
				task_run_states: [
					{
						id: "immediate-running-1",
						timestamp: "2023-09-27T15:50:40.000000+00:00",
						type: "RUNNING",
						name: "Running",
					},
					{
						id: "immediate-awaiting-1",
						timestamp: "2023-09-27T15:50:43.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "immediate-retrying-1",
						timestamp: "2023-09-27T15:50:43.000000+00:00",
						type: "RUNNING",
						name: "Retrying",
					},
					{
						id: "immediate-awaiting-2",
						timestamp: "2023-09-27T15:50:46.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "immediate-retrying-2",
						timestamp: "2023-09-27T15:50:46.000000+00:00",
						type: "RUNNING",
						name: "Retrying",
					},
					{
						id: "immediate-awaiting-3",
						timestamp: "2023-09-27T15:50:49.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "immediate-retrying-3",
						timestamp: "2023-09-27T15:50:49.000000+00:00",
						type: "RUNNING",
						name: "Retrying",
					},
					{
						id: "immediate-awaiting-4",
						timestamp: "2023-09-27T15:50:52.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "immediate-failed",
						timestamp: "2023-09-27T15:50:52.000000+00:00",
						type: "FAILED",
						name: "Failed",
					},
				],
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
				task_run_states: [
					{
						id: "instant-running",
						timestamp: "2023-09-27T15:50:54.000000+00:00",
						type: "RUNNING",
						name: "Running",
					},
					{
						id: "instant-awaiting",
						timestamp: "2023-09-27T15:50:55.000000+00:00",
						type: "SCHEDULED",
						name: "AwaitingRetry",
					},
					{
						id: "instant-retrying",
						timestamp: "2023-09-27T15:50:56.000000+00:00",
						type: "RUNNING",
						name: "Retrying",
					},
					{
						id: "instant-completed",
						timestamp: "2023-09-27T15:50:56.000000+00:00",
						type: "COMPLETED",
						name: "Completed",
					},
				],
			},
		],
	],
	artifacts: [],
	states: [],
};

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
				http.post(buildApiUrl("/events/filter"), () => {
					return HttpResponse.json(DemoEvents);
				}),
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
				http.post(buildApiUrl("/events/filter"), () => {
					return HttpResponse.json(DemoEvents);
				}),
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
