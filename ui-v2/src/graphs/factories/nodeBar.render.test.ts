import { Container } from "pixi.js";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { BarStyle } from "@/graphs/factories/bar";
import type { RunGraphNode } from "@/graphs/models/RunGraph";

const mocks = vi.hoisted(() => ({
	barFactory: vi.fn(),
	selectedBorderFactory: vi.fn(),
	waitForSettings: vi.fn(),
	waitForStyles: vi.fn(),
}));

vi.mock("@/graphs/factories/bar", () => ({
	barFactory: mocks.barFactory,
}));
vi.mock("@/graphs/factories/selectedBorder", () => ({
	selectedBorderFactory: mocks.selectedBorderFactory,
}));
vi.mock("@/graphs/objects/selection", () => ({
	isSelected: () => false,
}));
vi.mock("@/graphs/objects/settings", () => ({
	getHorizontalColumnSize: () => 10,
	layout: {
		isLeftAligned: () => false,
		isTemporal: () => true,
	},
	waitForSettings: mocks.waitForSettings,
}));
vi.mock("@/graphs/objects/styles", () => ({
	waitForStyles: mocks.waitForStyles,
}));

import { nodeBarFactory } from "./nodeBar";

const startTime = new Date("2024-01-01T00:00:00.000Z");

let barElements: Container[];
let barStyles: BarStyle[][];

beforeEach(() => {
	barElements = [];
	barStyles = [];
	mocks.barFactory.mockReset();
	mocks.barFactory.mockImplementation(async () => {
		const element = new Container();
		const styles: BarStyle[] = [];
		barElements.push(element);
		barStyles.push(styles);

		return {
			element,
			render: vi.fn(async (style: BarStyle) => {
				styles.push(style);
				return element;
			}),
		};
	});
	mocks.selectedBorderFactory.mockReset();
	mocks.selectedBorderFactory.mockResolvedValue({
		element: new Container(),
		render: vi.fn(async () => new Container()),
	});
	mocks.waitForSettings.mockReset();
	mocks.waitForSettings.mockResolvedValue({ isDependency: () => false });
	mocks.waitForStyles.mockReset();
	mocks.waitForStyles.mockResolvedValue({
		nodeHeight: 16,
		nodeRadius: 6,
		node: ({ state_type }: RunGraphNode) => ({ background: state_type }),
		waiting: { background: "pending" },
	});
});

function at(seconds: number): Date {
	return new Date(startTime.getTime() + seconds * 1000);
}

function state(
	id: string,
	name: string,
	type: RunGraphNode["state_type"],
	seconds: number,
) {
	return { id, name, type, timestamp: at(seconds) };
}

function createNode(
	overrides: Partial<RunGraphNode> = {},
): RunGraphNode {
	return {
		kind: "task-run",
		id: "task-run-id",
		label: "task",
		state_type: "FAILED",
		start_time: startTime,
		end_time: at(8),
		parents: [],
		children: [],
		artifacts: [],
		...overrides,
	};
}

describe("nodeBarFactory rendering", () => {
	it("separates adjacent same-state attempts with a visible boundary", async () => {
		const node = createNode({
			task_run_states: [
				state("running-1", "Running", "RUNNING", 0),
				state("awaiting-1", "AwaitingRetry", "SCHEDULED", 2),
				state("retrying-1", "Retrying", "RUNNING", 2),
				state("awaiting-2", "AwaitingRetry", "SCHEDULED", 4),
				state("retrying-2", "Retrying", "RUNNING", 4),
				state("awaiting-3", "AwaitingRetry", "SCHEDULED", 6),
				state("retrying-3", "Retrying", "RUNNING", 6),
				state("awaiting-4", "AwaitingRetry", "SCHEDULED", 8),
				state("failed", "Failed", "FAILED", 8),
			],
		});
		const nodeBar = await nodeBarFactory();

		await nodeBar.render(node);

		const boundaryElements = barElements.slice(4);
		const boundaryStyles = barStyles.slice(4).map((styles) => styles[0]);
		expect(boundaryElements).toHaveLength(3);
		expect(boundaryElements.map(({ x }) => x)).toEqual([20, 40, 60]);
		expect(boundaryElements.map(({ zIndex }) => zIndex)).toEqual([2, 2, 2]);
		expect(boundaryStyles).toEqual([
			expect.objectContaining({
				width: 2,
				radius: 6,
				background: "pending",
				capLeft: false,
				capRight: false,
			}),
			expect.objectContaining({
				width: 2,
				radius: 6,
				background: "pending",
				capLeft: false,
				capRight: false,
			}),
			expect.objectContaining({
				width: 2,
				radius: 6,
				background: "pending",
				capLeft: false,
				capRight: false,
			}),
		]);
	});

	it("keeps a zero-duration final attempt marker inside the node width", async () => {
		const node = createNode({
			state_type: "COMPLETED",
			end_time: at(3),
			task_run_states: [
				state("running", "Running", "RUNNING", 0),
				state("awaiting-retry", "AwaitingRetry", "SCHEDULED", 2),
				state("retrying", "Retrying", "RUNNING", 3),
				state("completed", "Completed", "COMPLETED", 3),
			],
		});
		const nodeBar = await nodeBarFactory();

		await nodeBar.render(node);

		const marker = barElements[2];
		const markerStyle = barStyles[2][0];
		expect(marker.x).toBe(24);
		expect(marker.x + 6).toBeLessThanOrEqual(30);
		expect(markerStyle).toMatchObject({
			width: 6,
			capLeft: false,
			capRight: true,
		});
	});

	it("keeps a final instant retry visible beside the first attempt on a minimum-width node", async () => {
		const node = createNode({
			state_type: "COMPLETED",
			end_time: at(0.1),
			task_run_states: [
				state("running", "Running", "RUNNING", 0),
				state("awaiting-retry", "AwaitingRetry", "SCHEDULED", 0.1),
				state("retrying", "Retrying", "RUNNING", 0.1),
				state("completed", "Completed", "COMPLETED", 0.1),
			],
		});
		const nodeBar = await nodeBarFactory();

		await nodeBar.render(node);

		const firstAttempt = barElements[0];
		const finalAttempt = barElements[1];
		expect(firstAttempt.x).toBe(0);
		expect(finalAttempt.x).toBe(6);
		expect(finalAttempt.x).toBeGreaterThanOrEqual(firstAttempt.x + 6);
		expect(finalAttempt.x + 6).toBe(12);
		expect(barStyles[1][0]).toMatchObject({
			width: 6,
			capLeft: false,
			capRight: true,
		});
	});

	it("clamps a short final attempt to the node endpoint", async () => {
		const node = createNode({
			state_type: "COMPLETED",
			end_time: at(10),
			task_run_states: [
				state("running", "Running", "RUNNING", 0),
				state("awaiting-retry", "AwaitingRetry", "SCHEDULED", 1),
				state("retrying", "Retrying", "RUNNING", 9.9),
				state("completed", "Completed", "COMPLETED", 10),
			],
		});
		const nodeBar = await nodeBarFactory();

		await nodeBar.render(node);

		const finalAttempt = barElements[2];
		expect(finalAttempt.x).toBe(94);
		expect(finalAttempt.x + 6).toBe(100);
		expect(barStyles[2][0]).toMatchObject({
			width: 1,
			capLeft: false,
			capRight: true,
		});
	});

	it("keeps the boundary visible before a clamped same-state retry", async () => {
		const node = createNode({
			state_type: "FAILED",
			end_time: at(10.1),
			task_run_states: [
				state("running", "Running", "RUNNING", 0),
				state("awaiting-retry", "AwaitingRetry", "SCHEDULED", 10),
				state("retrying", "Retrying", "RUNNING", 10),
				state("failed", "Failed", "FAILED", 10.1),
			],
		});
		const nodeBar = await nodeBarFactory();

		await nodeBar.render(node);

		const finalAttempt = barElements[1];
		const boundary = barElements[2];
		expect(barStyles[0][0].background).toBe("FAILED");
		expect(barStyles[1][0].background).toBe("FAILED");
		expect(finalAttempt.x).toBe(95);
		expect(boundary.x).toBe(finalAttempt.x);
		expect(boundary.zIndex).toBe(2);
	});
});
