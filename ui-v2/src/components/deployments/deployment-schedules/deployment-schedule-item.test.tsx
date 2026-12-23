import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createWrapper } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { DeploymentScheduleItem } from "./deployment-schedule-item";

const ACTIVE_SCHEDULE = {
	id: "schedule-1",
	created: new Date().toISOString(),
	updated: new Date().toISOString(),
	deployment_id: "deployment-1",
	active: true,
	max_scheduled_runs: null,
	schedule: {
		interval: 3600,
		anchor_date: new Date().toISOString(),
		timezone: "UTC",
	},
};

const PAUSED_SCHEDULE = {
	id: "schedule-2",
	created: new Date().toISOString(),
	updated: new Date().toISOString(),
	deployment_id: "deployment-1",
	active: false,
	max_scheduled_runs: null,
	schedule: {
		interval: 3600,
		anchor_date: new Date().toISOString(),
		timezone: "UTC",
	},
};

const getStatusIndicator = (container: HTMLElement) => {
	const triggers = container.querySelectorAll('[data-slot="tooltip-trigger"]');
	return triggers[0] as HTMLElement;
};

describe("DeploymentScheduleItem", () => {
	it("shows the schedule timezone so identical cron schedules can be told apart", () => {
		const cronSchedule = (timezone: string) => ({
			...ACTIVE_SCHEDULE,
			schedule: { cron: "30 2 * * 1-5", timezone, day_or: true },
		});

		render(
			<DeploymentScheduleItem
				deploymentSchedule={cronSchedule("America/Chicago")}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		expect(screen.getByText(/, America\/Chicago$/)).toBeVisible();
	});

	it("shows active status when schedule is active and controls are not disabled", async () => {
		const user = userEvent.setup();

		const { container } = render(
			<DeploymentScheduleItem
				deploymentSchedule={ACTIVE_SCHEDULE}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		await user.hover(getStatusIndicator(container));
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toHaveTextContent(
				"Schedule is active",
			);
		});
	});

	it("shows active status when schedule is active even when controls are disabled", async () => {
		const user = userEvent.setup();

		const { container } = render(
			<DeploymentScheduleItem
				deploymentSchedule={ACTIVE_SCHEDULE}
				disabled={true}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		await user.hover(getStatusIndicator(container));
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toHaveTextContent(
				"Schedule is active",
			);
		});
	});

	it("shows paused status when schedule is paused", async () => {
		const user = userEvent.setup();

		const { container } = render(
			<DeploymentScheduleItem
				deploymentSchedule={PAUSED_SCHEDULE}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		await user.hover(getStatusIndicator(container));
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toHaveTextContent(
				"Schedule is paused",
			);
		});
	});

	it("disables the toggle switch when disabled prop is true", () => {
		render(
			<DeploymentScheduleItem
				deploymentSchedule={ACTIVE_SCHEDULE}
				disabled={true}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		const toggle = screen.getByRole("switch");
		expect(toggle).toBeDisabled();
	});

	it("enables the toggle switch when disabled prop is false", () => {
		render(
			<DeploymentScheduleItem
				deploymentSchedule={ACTIVE_SCHEDULE}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		const toggle = screen.getByRole("switch");
		expect(toggle).toBeEnabled();
	});

	it("wraps long raw rrule schedule titles so controls stay inside the card", () => {
		const rawRRule =
			"DTSTART:20240101T000000Z\nRRULE:FREQ=DAILY\nEXDATE:20240102T000000-0500";
		const rruleSchedule = {
			...ACTIVE_SCHEDULE,
			schedule: {
				rrule: rawRRule,
				timezone: "UTC",
			},
		};

		render(
			<DeploymentScheduleItem
				deploymentSchedule={rruleSchedule}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		const title = screen.getByText((_, element) => {
			return (
				element?.tagName === "P" && element.textContent === `${rawRRule}, UTC`
			);
		});
		expect(title).toHaveClass("min-w-0", "wrap-anywhere");
	});
});

describe("DeploymentScheduleItem time format", () => {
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

	it("describes a cron schedule with the selected clock", () => {
		render(
			<DeploymentScheduleItem
				deploymentSchedule={{
					...ACTIVE_SCHEDULE,
					schedule: { cron: "0 13 * * *", timezone: "UTC", day_or: true },
				}}
				disabled={false}
				onEditSchedule={() => {}}
			/>,
			{ wrapper: createWrapper() },
		);

		expect(screen.getByText("At 01:00 PM, UTC")).toBeVisible();
		expect(
			screen.getByRole("switch", { name: "toggle At 01:00 PM, UTC" }),
		).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("At 13:00, UTC")).toBeVisible();
		expect(
			screen.getByRole("switch", { name: "toggle At 13:00, UTC" }),
		).toBeVisible();
	});
});
