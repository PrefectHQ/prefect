import { useQueries, useSuspenseQueries } from "@tanstack/react-query";
import { useDeferredValue, useMemo } from "react";
import { buildListAutomationsQuery } from "@/api/automations";
import { buildListFilterBlockDocumentsQuery } from "@/api/block-documents";
import { buildFilterDeploymentsQuery } from "@/api/deployments";
import { buildListFlowsQuery } from "@/api/flows";
import { buildFilterWorkPoolsQuery } from "@/api/work-pools";
import { buildFilterWorkQueuesQuery } from "@/api/work-queues";

export type ResourceOption = {
	id: string;
	name: string;
	type:
		| "automation"
		| "block"
		| "deployment"
		| "flow"
		| "work-pool"
		| "work-queue";
	resourceId: string;
};

export const useResourceOptions = (): { resourceOptions: ResourceOption[] } => {
	const [
		{ data: automations },
		{ data: blocks },
		{ data: deployments },
		{ data: flows, isPending: flowsPending },
		{ data: workPools },
		{ data: workQueues },
	] = useQueries({
		queries: [
			buildListAutomationsQuery(),
			buildListFilterBlockDocumentsQuery(),
			buildFilterDeploymentsQuery(),
			buildListFlowsQuery(),
			buildFilterWorkPoolsQuery(),
			buildFilterWorkQueuesQuery(),
		],
	});

	// Deployments and flows are paged independently by creation time.
	const missingFlowQueries = useMemo(() => {
		if (!deployments || !flows) return [];
		const ids = new Set(deployments.map((d) => d.flow_id));
		for (const flow of flows) ids.delete(flow.id);
		if (!ids.size) return [];
		return [
			buildListFlowsQuery({
				flows: { operator: "and_", id: { any_: [...ids] } },
				offset: 0,
				sort: "NAME_ASC",
			}),
		];
	}, [deployments, flows]);

	// Keep the other options usable while the missing names load.
	const deferredQueries = useDeferredValue(missingFlowQueries, []);
	const [lookup] = useSuspenseQueries({ queries: deferredQueries });
	const missingFlows = lookup?.data;
	const waitingForFlows =
		flowsPending || deferredQueries !== missingFlowQueries;

	const resourceOptions = useMemo(() => {
		const options: ResourceOption[] = [];

		for (const a of automations ?? []) {
			options.push({
				id: a.id,
				name: a.name,
				type: "automation",
				resourceId: `prefect.automation.${a.id}`,
			});
		}

		for (const b of blocks ?? []) {
			options.push({
				id: b.id,
				name: b.name ?? "",
				type: "block",
				resourceId: `prefect.block-document.${b.id}`,
			});
		}

		const flowNames = new Map(
			[...(missingFlows ?? []), ...(flows ?? [])].map((flow) => [
				flow.id,
				flow.name,
			]),
		);
		for (const d of deployments ?? []) {
			const flowName = flowNames.get(d.flow_id);
			if (!flowName && waitingForFlows) continue;
			options.push({
				id: d.id,
				name: flowName ? `${flowName}/${d.name}` : d.name,
				type: "deployment",
				resourceId: `prefect.deployment.${d.id}`,
			});
		}

		for (const f of flows ?? []) {
			options.push({
				id: f.id,
				name: f.name,
				type: "flow",
				resourceId: `prefect.flow.${f.id}`,
			});
		}

		for (const wp of workPools ?? []) {
			options.push({
				id: wp.name,
				name: wp.name,
				type: "work-pool",
				resourceId: `prefect.work-pool.${wp.name}`,
			});
		}

		for (const wq of workQueues ?? []) {
			options.push({
				id: wq.id,
				name: wq.name,
				type: "work-queue",
				resourceId: `prefect.work-queue.${wq.id}`,
			});
		}

		return options;
	}, [
		automations,
		blocks,
		deployments,
		flows,
		missingFlows,
		waitingForFlows,
		workPools,
		workQueues,
	]);

	return { resourceOptions };
};
