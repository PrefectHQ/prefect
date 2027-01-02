import { Container } from "pixi.js";
import { DEFAULT_NODE_CONTAINER_NAME } from "@/graphs/consts";
import { animationFactory } from "@/graphs/factories/animation";
import {
	type ArtifactFactory,
	artifactFactory,
} from "@/graphs/factories/artifact";
import {
	type FlowRunContainer,
	flowRunContainerFactory,
} from "@/graphs/factories/nodeFlowRun";
import {
	type TaskRunContainer,
	taskRunContainerFactory,
} from "@/graphs/factories/nodeTaskRun";
import { isPendingPlaceholderNode } from "@/graphs/factories/nodeBar";
import type { RunGraphArtifact } from "@/graphs/models";
import type { BoundsContainer } from "@/graphs/models/boundsContainer";
import type { Pixels } from "@/graphs/models/layout";
import type { RunGraphData, RunGraphNode } from "@/graphs/models/RunGraph";
import { waitForApplication } from "@/graphs/objects";
import { waitForConfig } from "@/graphs/objects/config";
import { waitForCull } from "@/graphs/objects/culling";
import { emitter } from "@/graphs/objects/events";
import { isSelected, selectItem } from "@/graphs/objects/selection";
import { layout, waitForSettings } from "@/graphs/objects/settings";
import { waitForStyles } from "@/graphs/objects/styles";

export type NodeContainerFactory = Awaited<
	ReturnType<typeof nodeContainerFactory>
>;

// eslint-disable-next-line @typescript-eslint/explicit-function-return-type
export async function nodeContainerFactory(
	node: RunGraphNode,
	nestedGraphData: RunGraphData | undefined,
) {
	const config = await waitForConfig();
	const styles = await waitForStyles();
	const application = await waitForApplication();
	await waitForCull();
	const settings = await waitForSettings();
	let artifactsContainer: Container | null = null;
	const artifacts: Map<string, ArtifactFactory> = new Map();
	const { animate } = await animationFactory();
	const {
		element: container,
		render: renderNode,
		bar,
	} = await getNodeFactory(node, nestedGraphData);

	let internalNode = node;
	let internalNestedGraphData = nestedGraphData;
	let cacheKey: string | null = null;
	let nodeIsSelected = false;
	let initialized = false;
	let isTicking = false;

	// Mark container as cullable for PixiJS v8 native viewport culling
	container.cullable = true;

	container.eventMode = "static";
	container.cursor = "pointer";
	container.name = DEFAULT_NODE_CONTAINER_NAME;

	container.on("click", (event) => {
		event.stopPropagation();
		selectItem({ kind: internalNode.kind, id: internalNode.id });
	});

	if (shouldNodeTick(internalNode)) {
		startTicking();
	}

	emitter.on("itemSelected", () => {
		const isCurrentlySelected = isSelected({
			kind: internalNode.kind,
			id: internalNode.id,
		});

		if (isCurrentlySelected !== nodeIsSelected) {
			nodeIsSelected = isCurrentlySelected;
			renderNode(internalNode, internalNestedGraphData);
		}
	});

	async function render(
		newNodeData: RunGraphNode,
		newNested: RunGraphData | undefined,
	): Promise<BoundsContainer> {
		internalNode = newNodeData;
		internalNestedGraphData = newNested;

		const currentCacheKey = getNodeCacheKey(newNodeData);

		if (currentCacheKey === cacheKey) {
			return container;
		}

		cacheKey = currentCacheKey;

		await Promise.all([
			renderNode(newNodeData, newNested),
			createArtifacts(newNodeData.artifacts),
		]);

		if (shouldNodeTick(newNodeData)) {
			startTicking();
		} else {
			stopTicking();
		}

		return container;
	}

	async function createArtifacts(
		artifactsData?: RunGraphArtifact[],
	): Promise<void> {
		if (!artifactsData) {
			return;
		}

		createArtifactsContainer();

		if (settings.disableArtifacts || !layout.isTemporal()) {
			return;
		}

		const promises: Promise<void>[] = [];

		for (const artifact of artifactsData) {
			promises.push(createArtifact(artifact));
		}

		await Promise.all(promises);

		alignArtifacts();
	}

	async function createArtifact(artifact: RunGraphArtifact): Promise<void> {
		if (artifacts.has(artifact.id)) {
			return artifacts.get(artifact.id)!.render(artifact);
		}

		const factory = await artifactFactory(artifact, {
			enableLocalClickHandling: true,
		});

		artifacts.set(artifact.id, factory);

		artifactsContainer!.addChild(factory.element);

		return factory.render(artifact);
	}

	function createArtifactsContainer(): void {
		if (layout.isTemporal() && !settings.disableArtifacts) {
			if (!artifactsContainer) {
				artifactsContainer = new Container();
			}

			container.addChild(artifactsContainer);
			return;
		}

		if (artifactsContainer) {
			container.removeChild(artifactsContainer);
		}
	}

	function alignArtifacts(): void {
		if (!artifactsContainer) {
			return;
		}

		const { artifactsGap, artifactsNodeOverlap } = styles;
		let x = 0;

		for (const artifact of artifacts.values()) {
			artifact.element.position.x = x;
			x += artifact.element.width + artifactsGap;
		}

		artifactsContainer.position.y =
			-artifactsContainer.height + artifactsNodeOverlap;

		if (artifactsContainer.width < bar.width) {
			artifactsContainer.position.x = bar.width - artifactsContainer!.width;
		}
	}

	function startTicking(): void {
		if (isTicking) {
			return;
		}

		application.ticker.add(tick);
		isTicking = true;
	}

	function stopTicking(): void {
		if (!isTicking) {
			return;
		}

		application.ticker.remove(tick);
		isTicking = false;
	}

	function tick(): void {
		render(internalNode, internalNestedGraphData);
	}

	async function getNodeFactory(
		nodeData: RunGraphNode,
		nestedGraph: RunGraphData | undefined,
	): Promise<TaskRunContainer | FlowRunContainer> {
		const { kind } = nodeData;

		switch (kind) {
			case "task-run":
				return await taskRunContainerFactory(nodeData, nestedGraph);
			case "flow-run":
				return await flowRunContainerFactory(nodeData);
			default: {
				const exhaustive: never = kind;
				throw new Error(`switch does not have case for value: ${exhaustive}`);
			}
		}
	}

	function getNodeCacheKey(nodeData: RunGraphNode): string {
		const artifactCacheKey = nodeData.artifacts
			?.map((artifact) => {
				if (artifact.type === "progress") {
					return `${artifact.id}-${artifact.data}`;
				}
				return artifact.id;
			})
			.join("|");

		const hasNestedGraph = Boolean(internalNestedGraphData);
		const nestedGraphTaskRunStatesCacheKey =
			getNestedGraphTaskRunStatesCacheKey(internalNestedGraphData);

		const values = [
			nodeData.state_type,
			getNodeCacheEndTime(nodeData),
			getNodeTaskRunStatesCacheKey(nodeData),
			nestedGraphTaskRunStatesCacheKey,
			layout.horizontal,
			layout.horizontalScaleMultiplier,
			config.theme,
			settings.disableArtifacts || artifactCacheKey,
			hasNestedGraph,
		];

		return values.join("-");
	}

	function setPosition({ x, y }: Pixels): void {
		animate(
			container,
			{
				x,
				y,
			},
			!initialized,
		);

		initialized = true;
	}

	return {
		element: container,
		render,
		bar,
		setPosition,
	};
}

export function shouldNodeTick(nodeData: RunGraphNode): boolean {
	return !nodeData.end_time && !isPendingPlaceholderNode(nodeData);
}

export function getNodeCacheEndTime(
	nodeData: RunGraphNode,
	now = new Date(),
): number | string {
	if (isPendingPlaceholderNode(nodeData)) {
		return "pending-placeholder";
	}

	return (nodeData.end_time ?? now).getTime();
}

export function getNodeTaskRunStatesCacheKey(nodeData: RunGraphNode): string {
	return JSON.stringify(
		nodeData.task_run_states?.map(({ id, timestamp, type, name }) => [
			id,
			timestamp.getTime(),
			type,
			name,
		]) ?? [],
	);
}

export function getNestedGraphTaskRunStatesCacheKey(
	nestedGraphData: RunGraphData | undefined,
): string {
	if (!nestedGraphData) {
		return "";
	}

	return JSON.stringify(
		[...nestedGraphData.nodes.values()].map((node) => [
			node.id,
			getNodeTaskRunStatesCacheKey(node),
		]),
	);
}
