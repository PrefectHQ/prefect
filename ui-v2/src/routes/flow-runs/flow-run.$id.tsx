import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/flow-runs/flow-run/$id")({
	beforeLoad: ({ params, search, location }) => {
		redirect({
			to: "/runs/flow-run/$id",
			params: { id: params.id },
			search,
			hash: location.hash,
			throw: true,
		});
	},
});
