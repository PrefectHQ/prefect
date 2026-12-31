import { createFileRoute, Navigate, redirect } from "@tanstack/react-router";
import { z } from "zod";
import { useAuthSafe } from "@/auth";
import { LoginPage } from "@/components/auth/login-page";
import { PrefectLoading } from "@/components/ui/loading";
import { isSafeRedirectPath, loginDestination } from "@/utils";

const redirectPath = z
	.string()
	.refine(isSafeRedirectPath)
	.optional()
	.catch(undefined);
const loginSearchSchema = z.object({
	redirectTo: redirectPath,
	// V1 login bookmarks use redirect instead of redirectTo.
	redirect: redirectPath,
});

export const Route = createFileRoute("/login")({
	validateSearch: loginSearchSchema,
	beforeLoad: ({ context, search }) => {
		// If already authenticated, redirect away from login page
		if (!context.auth.isLoading && context.auth.isAuthenticated) {
			redirect({
				...loginDestination(search.redirectTo ?? search.redirect),
				throw: true,
			});
		}
	},
	component: function LoginRouteComponent() {
		const search = Route.useSearch();
		const redirectTo = search.redirectTo ?? search.redirect;
		const auth = useAuthSafe();

		// If auth context is not available (e.g., in tests), just render the login page
		if (!auth) {
			return <LoginPage redirectTo={redirectTo} />;
		}

		// Show loading state while auth is initializing
		if (auth.isLoading) {
			return <PrefectLoading />;
		}

		// Redirect to dashboard if already authenticated
		// (This handles the case where beforeLoad didn't catch it due to loading state)
		if (auth.isAuthenticated) {
			return <Navigate {...loginDestination(redirectTo)} replace={true} />;
		}

		return <LoginPage redirectTo={redirectTo} />;
	},
});
