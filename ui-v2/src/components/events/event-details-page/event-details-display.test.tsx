import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	Outlet,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen, waitFor } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { createContext, type ReactNode, useContext } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Event } from "@/api/events";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { EventDetailsDisplay } from "./event-details-display";

const TestChildrenContext = createContext<ReactNode>(null);

function RenderTestChildren() {
	const children = useContext(TestChildrenContext);
	return (
		<>
			{children}
			<Outlet />
		</>
	);
}

const renderWithRouter = async (ui: ReactNode) => {
	const rootRoute = createRootRoute({
		component: RenderTestChildren,
	});

	const router = createRouter({
		routeTree: rootRoute,
		history: createMemoryHistory({ initialEntries: ["/"] }),
	});

	const result = render(
		<TestChildrenContext.Provider value={ui}>
			<RouterProvider router={router} />
		</TestChildrenContext.Provider>,
	);

	await waitFor(() => {
		expect(router.state.status).toBe("idle");
	});

	return result;
};

const createMockEvent = (overrides: Partial<Event> = {}): Event => ({
	id: "test-event-id",
	occurred: "2024-06-15T14:30:45.000Z",
	event: "prefect.flow-run.Completed",
	resource: {
		"prefect.resource.id": "prefect.flow-run.abc-123",
		"prefect.resource.name": "my-flow-run",
	},
	related: [],
	payload: {},
	received: new Date().toISOString(),
	...overrides,
});

describe("EventDetailsDisplay", () => {
	it("renders event name correctly formatted", async () => {
		const event = createMockEvent({
			event: "prefect.flow-run.Completed",
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Event")).toBeInTheDocument();
		expect(screen.getByText("prefect.flow-run.Completed")).toBeInTheDocument();
	});

	it("renders occurred time in correct format (yyyy/MM/dd hh:mm:ss a)", async () => {
		const event = createMockEvent({
			occurred: "2024-06-15T14:30:45.000Z",
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Occurred")).toBeInTheDocument();
		expect(screen.getByText("2024/06/15 02:30:45 PM")).toBeInTheDocument();
	});

	it("renders EventResourceDisplay component", async () => {
		const event = createMockEvent({
			resource: {
				"prefect.resource.id": "prefect.flow-run.abc-123",
				"prefect.resource.name": "my-test-flow-run",
			},
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Resource")).toBeInTheDocument();
		expect(screen.getByText("my-test-flow-run")).toBeInTheDocument();
	});

	it("renders tags as badges when present", async () => {
		const event = createMockEvent({
			related: [
				{
					"prefect.resource.id": "prefect.tag.production",
					"prefect.resource.role": "tag",
				},
				{
					"prefect.resource.id": "prefect.tag.critical",
					"prefect.resource.role": "tag",
				},
			],
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Related Resources")).toBeInTheDocument();
		expect(screen.getByText("Tags")).toBeInTheDocument();
		expect(screen.getByText("production")).toBeInTheDocument();
		expect(screen.getByText("critical")).toBeInTheDocument();
	});

	it("handles events with no related resources or tags (empty state)", async () => {
		const event = createMockEvent({
			related: [],
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Event")).toBeInTheDocument();
		expect(screen.getByText("Occurred")).toBeInTheDocument();
		expect(screen.getByText("Resource")).toBeInTheDocument();
		expect(screen.queryByText("Related Resources")).not.toBeInTheDocument();
	});

	it("renders related resources with icons and type labels", async () => {
		const event = createMockEvent({
			related: [
				{
					"prefect.resource.id": "prefect.flow.flow-123",
					"prefect.resource.role": "flow",
					"prefect.resource.name": "my-flow",
				},
				{
					"prefect.resource.id": "prefect.deployment.deploy-456",
					"prefect.resource.role": "deployment",
					"prefect.resource.name": "my-deployment",
				},
			],
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Related Resources")).toBeInTheDocument();
		expect(screen.getByText("Flow")).toBeInTheDocument();
		expect(screen.getByText("my-flow")).toBeInTheDocument();
		expect(screen.getByText("Deployment")).toBeInTheDocument();
		expect(screen.getByText("my-deployment")).toBeInTheDocument();
	});

	it("renders both related resources and tags together", async () => {
		const event = createMockEvent({
			related: [
				{
					"prefect.resource.id": "prefect.flow.flow-123",
					"prefect.resource.role": "flow",
					"prefect.resource.name": "my-flow",
				},
				{
					"prefect.resource.id": "prefect.tag.production",
					"prefect.resource.role": "tag",
				},
			],
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("Related Resources")).toBeInTheDocument();
		expect(screen.getByText("Flow")).toBeInTheDocument();
		expect(screen.getByText("my-flow")).toBeInTheDocument();
		expect(screen.getByText("Tags")).toBeInTheDocument();
		expect(screen.getByText("production")).toBeInTheDocument();
	});

	it("formats different event types correctly", async () => {
		const event = createMockEvent({
			event: "prefect.task-run.Failed",
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("prefect.task-run.Failed")).toBeInTheDocument();
	});

	it("handles prefect-cloud event names", async () => {
		const event = createMockEvent({
			event: "prefect-cloud.workspace.Created",
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(
			screen.getByText("prefect-cloud.workspace.Created"),
		).toBeInTheDocument();
	});
});

describe("EventDetailsDisplay time format", () => {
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

	it("updates the occurred time when the time format changes", async () => {
		const event = createMockEvent({
			occurred: new Date(2024, 0, 15, 13, 30).toISOString(),
		});
		await renderWithRouter(<EventDetailsDisplay event={event} />);

		expect(screen.getByText("2024/01/15 01:30:00 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("2024/01/15 13:30:00")).toBeVisible();
	});
});
