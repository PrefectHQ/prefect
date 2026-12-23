import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { HttpResponse, http } from "msw";
import type { ReactNode } from "react";
import {
	afterEach,
	beforeAll,
	beforeEach,
	describe,
	expect,
	it,
	vi,
} from "vitest";
import { Toaster } from "@/components/ui/sonner";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import {
	createFakeDeployment,
	createFakeFlow,
	createFakeFlowRun,
} from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { FlowActionMenu, FlowDeploymentCount, FlowName } from "./cells";

beforeAll(() => {
	// Polyfill scrollIntoView used by cmdk
	Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
		configurable: true,
		value: vi.fn(),
	});
});

const FlowActionMenuRouter = ({ children }: { children: ReactNode }) => {
	const rootRoute = createRootRoute({
		component: () => (
			<>
				<Toaster />
				{children}
			</>
		),
	});
	const router = createRouter({
		routeTree: rootRoute,
		history: createMemoryHistory({ initialEntries: ["/"] }),
		context: { queryClient: new QueryClient() },
	});
	return <RouterProvider router={router} />;
};

const renderMenu = async (children: ReactNode) => {
	await waitFor(() =>
		render(<FlowActionMenuRouter>{children}</FlowActionMenuRouter>, {
			wrapper: createWrapper(),
		}),
	);
};

const mockCount = (flowId: string, count: number) => {
	const countDeployments = vi.fn();
	server.use(
		http.post(buildApiUrl("/ui/flows/count-deployments"), () => {
			countDeployments();
			return HttpResponse.json({ [flowId]: count });
		}),
	);
	return countDeployments;
};

const mockPaginate = (results: ReturnType<typeof createFakeDeployment>[]) => {
	server.use(
		http.post(buildApiUrl("/deployments/paginate"), () =>
			HttpResponse.json({
				results,
				count: results.length,
				page: 1,
				pages: 1,
				limit: 10,
			}),
		),
	);
};

const openMenu = async () => {
	const user = userEvent.setup();
	await user.click(await screen.findByRole("button", { name: /open menu/i }));
	return user;
};

describe("FlowActionMenu", () => {
	it("renders no standalone Run button in the row", async () => {
		const flow = createFakeFlow();
		mockCount(flow.id, 1);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);

		expect(screen.getByRole("button", { name: /open menu/i })).toBeVisible();
		expect(
			screen.queryByRole("button", { name: "Run" }),
		).not.toBeInTheDocument();
	});

	it("lists Run first in the overflow menu when the flow has deployments", async () => {
		const flow = createFakeFlow();
		mockCount(flow.id, 2);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);
		await openMenu();

		await waitFor(() =>
			expect(
				screen.getAllByRole("menuitem").map((item) => item.textContent),
			).toEqual(["Run", "Copy ID", "Delete", "Automate"]),
		);
	});

	it("omits the Run menu item when the flow has no deployments", async () => {
		const flow = createFakeFlow();
		mockCount(flow.id, 0);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);
		await openMenu();

		await waitFor(() =>
			expect(
				screen.getAllByRole("menuitem").map((item) => item.textContent),
			).toEqual(["Copy ID", "Delete", "Automate"]),
		);
		expect(
			screen.queryByRole("menuitem", { name: "Run" }),
		).not.toBeInTheDocument();
	});

	it("omits the Run menu item when the count request fails", async () => {
		const flow = createFakeFlow();
		server.use(
			http.post(buildApiUrl("/ui/flows/count-deployments"), () =>
				HttpResponse.error(),
			),
		);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);
		await openMenu();

		await waitFor(() =>
			expect(
				screen.getByRole("menuitem", { name: "Copy ID" }),
			).toBeInTheDocument(),
		);
		expect(
			screen.queryByRole("menuitem", { name: "Run" }),
		).not.toBeInTheDocument();
	});

	it("shares the count query with FlowDeploymentCount", async () => {
		const flow = createFakeFlow();
		const countDeployments = mockCount(flow.id, 3);
		await renderMenu(
			<>
				<FlowDeploymentCount row={{ original: flow }} />
				<FlowActionMenu row={{ original: flow }} />
			</>,
		);

		await waitFor(() => expect(countDeployments).toHaveBeenCalledTimes(1));
	});

	it("opens the run dialog from the menu", async () => {
		const flow = createFakeFlow({ name: "my-flow" });
		mockCount(flow.id, 1);
		mockPaginate([]);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);
		const user = await openMenu();

		await user.click(await screen.findByRole("menuitem", { name: "Run" }));

		expect(
			await screen.findByRole("dialog", { name: "Run my-flow" }),
		).toBeVisible();
	});

	it("preselects a single deployment, creates nothing until Quick run, and closes on success", async () => {
		const flow = createFakeFlow();
		const deployment = createFakeDeployment({ flow_id: flow.id });
		mockCount(flow.id, 1);
		mockPaginate([deployment]);
		const createFlowRun = vi.fn();
		server.use(
			http.post(buildApiUrl("/deployments/:id/create_flow_run"), () => {
				createFlowRun();
				return HttpResponse.json(createFakeFlowRun());
			}),
		);
		await renderMenu(<FlowActionMenu row={{ original: flow }} />);
		const user = await openMenu();
		await user.click(await screen.findByRole("menuitem", { name: "Run" }));

		const dialog = await screen.findByRole("dialog", {
			name: `Run ${flow.name}`,
		});
		expect(
			await screen.findByRole("button", { name: "Select a deployment" }),
		).toHaveTextContent(deployment.name);
		expect(createFlowRun).not.toHaveBeenCalled();

		await user.click(screen.getByRole("button", { name: "Run" }));
		await user.click(
			await screen.findByRole("menuitem", { name: "Quick run" }),
		);

		await waitFor(() => expect(createFlowRun).toHaveBeenCalledTimes(1));
		await waitFor(() => expect(dialog).not.toBeInTheDocument());
	});
});

describe("FlowName time format", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
	});

	afterEach(() => {
		restoreLocalStorage();
	});

	// Simulates the preference being saved in another tab.
	const changeTimeFormat = (timeFormat: TimeFormat) => {
		act(() => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
			window.dispatchEvent(
				new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
			);
		});
	};

	it("updates the created date when the time format changes", async () => {
		const flow = createFakeFlow({
			created: new Date(2024, 0, 15, 13, 30).toISOString(),
		});
		await renderMenu(<FlowName row={{ original: flow }} />);

		expect(
			screen.getByText(/Created\s+Jan 15th, 2024 at 01:30 PM/),
		).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText(/Created\s+Jan 15th, 2024 at 13:30/)).toBeVisible();
	});
});
