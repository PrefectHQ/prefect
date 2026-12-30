import { createFileRoute, redirect } from "@tanstack/react-router";

export const Route = createFileRoute("/flow-runs/")({
	beforeLoad: ({ search, location }) => {
		redirect({
			throw: true,
			to: "/runs",
			search,
			hash: location.hash,
			replace: true,
		});
	},
});
