import type { Meta, StoryObj } from "@storybook/react";
import { fn } from "storybook/test";
import { createFakeLog, createFakeTaskRun } from "@/mocks";

import { RunLogs } from ".";

export default {
	title: "UI/RunLogs",
	component: (args) => (
		<div className="w-screen h-screen">
			<RunLogs {...args} />
		</div>
	),
} satisfies Meta<typeof RunLogs>;

type Story = StoryObj<typeof RunLogs>;

export const logs: Story = {
	name: "RunLogs",
	args: {
		logs: Array.from({ length: 100 }, () => createFakeLog()).sort((a, b) =>
			a.timestamp.localeCompare(b.timestamp),
		),
		taskRun: createFakeTaskRun(),
		onBottomReached: fn(),
	},
};

export const noLogs: Story = {
	args: {
		logs: [],
		taskRun: createFakeTaskRun(),
		onBottomReached: fn(),
	},
};

const ESC = String.fromCharCode(27);

export const ansiColors: Story = {
	name: "RunLogs (ANSI colors)",
	args: {
		logs: [
			createFakeLog({
				message: `${ESC}[32mgreen${ESC}[0m ${ESC}[31mred${ESC}[0m plain`,
			}),
			createFakeLog({
				message: `${ESC}[1m${ESC}[34mbold blue${ESC}[0m and ${ESC}[3m${ESC}[33myellow italic${ESC}[0m`,
			}),
			createFakeLog({
				message: `${ESC}[36mvisit https://example.com for details${ESC}[0m`,
			}),
		].sort((a, b) => a.timestamp.localeCompare(b.timestamp)),
		taskRun: createFakeTaskRun(),
		onBottomReached: fn(),
	},
};

export const collapsedTraceback: Story = {
	name: "RunLogs (collapsible traceback)",
	args: {
		logs: [
			createFakeLog({
				level: 20,
				message: "Flow run started",
				timestamp: "2026-12-04T10:00:00.000Z",
			}),
			createFakeLog({
				level: 40,
				timestamp: "2026-12-04T10:01:00.000Z",
				message: [
					"Encountered exception during execution:",
					"Traceback (most recent call last):",
					'  File "/app/flows/upload_region_data.py", line 46, in upload_region_data',
					"    check_data = make_pre_upload_check(",
					'  File "/app/tasks/pre_upload_checks.py", line 97, in make_pre_upload_check',
					"    raise PreDataUploadCheckError(",
					"forest_flow.PreDataUploadCheckError: The region data did not pass the quality check!",
				].join("\n"),
			}),
			createFakeLog({
				level: 20,
				message: "Flow run completed with errors",
				timestamp: "2026-12-04T10:02:00.000Z",
			}),
		].sort((a, b) => a.timestamp.localeCompare(b.timestamp)),
		taskRun: createFakeTaskRun(),
		onBottomReached: fn(),
	},
};
