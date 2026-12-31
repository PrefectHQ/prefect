import { createFileRoute, redirect } from "@tanstack/react-router";
import { buildGetWorkQueueQuery } from "@/api/work-queues";

export const Route = createFileRoute("/work-queues/work-queue/$id")({
	beforeLoad: async ({ params, context, search, location }) => {
		const queue = await context.queryClient.ensureQueryData(
			buildGetWorkQueueQuery(params.id),
		);
		if (!queue.work_pool_name) {
			redirect({ to: "/work-pools", replace: true, throw: true });
			return;
		}
		redirect({
			throw: true,
			to: "/work-pools/work-pool/$workPoolName/queue/$workQueueName",
			params: { workPoolName: queue.work_pool_name, workQueueName: queue.name },
			search,
			hash: location.hash,
			replace: true,
		});
	},
});
