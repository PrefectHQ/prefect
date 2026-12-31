import * as amplitude from "@amplitude/analytics-browser";
import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory } from "@tanstack/react-router";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { toast } from "sonner";
import {
	afterEach,
	beforeEach,
	describe,
	expect,
	it,
	type MockInstance,
	vi,
} from "vitest";
import { createFakeServerSettings } from "@/mocks";
import { App } from "../src/app";
import { createAppRouter } from "../src/router";

describe("Navigation tests", () => {
	let router: ReturnType<typeof createAppRouter>;
	let queryClient: QueryClient;

	beforeEach(() => {
		queryClient = new QueryClient();
		router = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/"] }),
		});
	});

	it.each([
		["/dashboard", "Dashboard"],
		["/runs", "Runs"],
		["/flows", "Flows"],
		["/work-pools", "Work Pools"],
		["/blocks", "Blocks"],
		["/variables", "Variables"],
		["/automations", "Automations"],
		["/events", "Event Feed"],
		["/concurrency-limits", "Concurrency"],
		["/settings", "Settings"],
	])("can navigate to %s", async (path, text) => {
		const user = userEvent.setup();
		render(<App appRouter={router} appQueryClient={queryClient} />);
		await user.click(await screen.findByRole("link", { name: text }));
		await waitFor(() => {
			expect(router.state.location.pathname).toBe(path);
			expect(router.state.status).toBe("idle");
		});
	});
});

describe("Basic Auth pre-login behavior", () => {
	const validCredentials = "admin:secret";
	const expectedAuthHeader = `Basic ${btoa(validCredentials)}`;
	let localStorageStore: Map<string, string>;
	let localStorageSpies: MockInstance[];

	const setupBasicAuthServer = () => {
		const unauthorizedRequests: string[] = [];
		const authorizedRequests: string[] = [];

		const requireBasicAuth = (request: Request, path: string) => {
			if (request.headers.get("Authorization") !== expectedAuthHeader) {
				unauthorizedRequests.push(path);
				return HttpResponse.json(
					{ exception_message: "Unauthorized" },
					{ status: 401 },
				);
			}
			authorizedRequests.push(path);
			return null;
		};

		server.use(
			http.get(/\/ui-settings$/, () =>
				HttpResponse.json({
					api_url: "http://localhost:4200/api",
					csrf_enabled: false,
					auth: "BASIC",
					flags: [],
				}),
			),
			http.get(buildApiUrl("/admin/settings"), ({ request }) => {
				const unauthorized = requireBasicAuth(request, "/admin/settings");
				if (unauthorized) return unauthorized;
				return HttpResponse.json(
					createFakeServerSettings({
						server: { analytics_enabled: true },
					}),
				);
			}),
			http.get(buildApiUrl("/admin/version"), ({ request }) => {
				const unauthorized = requireBasicAuth(request, "/admin/version");
				if (unauthorized) return unauthorized;
				return HttpResponse.json("3.0.0");
			}),
			http.post(buildApiUrl("/flow_runs/filter"), ({ request }) => {
				const unauthorized = requireBasicAuth(request, "/flow_runs/filter");
				if (unauthorized) return unauthorized;
				return HttpResponse.json([]);
			}),
		);

		return { unauthorizedRequests, authorizedRequests };
	};

	beforeEach(() => {
		localStorageStore = new Map<string, string>();
		localStorageSpies = [
			vi
				.spyOn(localStorage, "getItem")
				.mockImplementation(
					(key: string) => localStorageStore.get(key) ?? null,
				),
			vi
				.spyOn(localStorage, "setItem")
				.mockImplementation((key: string, value: string) => {
					localStorageStore.set(key, value);
				}),
			vi.spyOn(localStorage, "removeItem").mockImplementation((key: string) => {
				localStorageStore.delete(key);
			}),
			vi.spyOn(localStorage, "clear").mockImplementation(() => {
				localStorageStore.clear();
			}),
		];
		vi.mocked(amplitude.init).mockClear();
		vi.mocked(amplitude.track).mockClear();
	});

	afterEach(() => {
		vi.unstubAllEnvs();
		for (const spy of localStorageSpies) {
			spy.mockRestore();
		}
	});

	it("does not request /admin/settings or /admin/version before login when analytics are configured", async () => {
		vi.stubEnv("VITE_AMPLITUDE_API_KEY", "test-key");
		const toastErrorSpy = vi.spyOn(toast, "error");
		const { unauthorizedRequests, authorizedRequests } = setupBasicAuthServer();
		const user = userEvent.setup();

		const queryClient = new QueryClient({
			defaultOptions: { queries: { retry: false } },
		});
		const router = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/login"] }),
		});

		render(<App appRouter={router} appQueryClient={queryClient} />);

		const passwordInput = await screen.findByPlaceholderText("admin:pass");
		await new Promise((resolve) => setTimeout(resolve, 50));

		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		expect(
			screen.queryByText("Authentication failed."),
		).not.toBeInTheDocument();

		await user.type(passwordInput, validCredentials);
		await user.click(screen.getByRole("button", { name: "Login" }));

		await waitFor(() => {
			expect(router.state.location.pathname).toBe("/dashboard");
		});
		await waitFor(() => {
			expect(vi.mocked(amplitude.track)).toHaveBeenCalledWith(
				"Web App Loaded",
				{ environment: "OSS", prefect_version: "3.0.0" },
			);
		});
		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		expect(authorizedRequests).toContain("/admin/settings");
		expect(authorizedRequests).toContain("/admin/version");
		toastErrorSpy.mockRestore();
	});

	it("does not run protected route loaders for /settings before auth resolves", async () => {
		vi.stubEnv("VITE_AMPLITUDE_API_KEY", "");
		const toastErrorSpy = vi.spyOn(toast, "error");
		const { unauthorizedRequests, authorizedRequests } = setupBasicAuthServer();
		const user = userEvent.setup();

		const queryClient = new QueryClient({
			defaultOptions: { queries: { retry: false } },
		});
		const router = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/settings"] }),
		});

		render(<App appRouter={router} appQueryClient={queryClient} />);

		const passwordInput = await screen.findByPlaceholderText("admin:pass");
		await waitFor(() => {
			expect(router.state.location.pathname).toBe("/login");
		});
		await new Promise((resolve) => setTimeout(resolve, 50));

		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		expect(
			screen.queryByText("Authentication failed."),
		).not.toBeInTheDocument();

		await user.type(passwordInput, validCredentials);
		await user.click(screen.getByRole("button", { name: "Login" }));

		await waitFor(() => {
			expect(router.state.location.pathname).toBe("/settings");
		});
		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		expect(authorizedRequests).toContain("/admin/version");
		expect(authorizedRequests).toContain("/admin/settings");
		toastErrorSpy.mockRestore();
	});

	it("does not run dashboard loader before auth resolves on /", async () => {
		vi.stubEnv("VITE_AMPLITUDE_API_KEY", "");
		const toastErrorSpy = vi.spyOn(toast, "error");
		const { unauthorizedRequests } = setupBasicAuthServer();
		const user = userEvent.setup();

		const queryClient = new QueryClient({
			defaultOptions: { queries: { retry: false } },
		});
		const router = createAppRouter({
			queryClient,
			history: createMemoryHistory({ initialEntries: ["/"] }),
		});

		render(<App appRouter={router} appQueryClient={queryClient} />);

		const passwordInput = await screen.findByPlaceholderText("admin:pass");
		await waitFor(() => {
			expect(router.state.location.pathname).toBe("/login");
		});
		await new Promise((resolve) => setTimeout(resolve, 50));

		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		expect(
			screen.queryByText("Authentication failed."),
		).not.toBeInTheDocument();

		await user.type(passwordInput, validCredentials);
		await user.click(screen.getByRole("button", { name: "Login" }));

		await waitFor(() => {
			expect(router.state.location.pathname).toBe("/dashboard");
		});
		expect(unauthorizedRequests).toEqual([]);
		expect(toastErrorSpy).not.toHaveBeenCalled();
		toastErrorSpy.mockRestore();
	});
});
