import { randUuid } from "@ngneat/falso";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import * as useIsOverflowingModule from "@/hooks/use-is-overflowing";
import type { TimeFormat } from "@/utils/date";
import { ScheduleBadge, ScheduleBadgeGroup } from ".";

describe("ScheduleBadge", () => {
	it("renders a cron schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				cron: "0 0 * * *",
				timezone: "UTC",
				day_or: false,
			},
		};

		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Active")).toBeInTheDocument();
		const badge = screen.getByText("At 12:00 AM");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent("At 12:00 AM (UTC)");
	});

	it("renders a diverging cron schedule using the raw cron string", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				cron: "0 0 * * SAT/2",
				timezone: "UTC",
				day_or: false,
			},
		};

		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Active")).toBeInTheDocument();
		expect(screen.getByText("0 0 * * SAT/2")).toBeInTheDocument();
		expect(screen.queryByText(/at 12:00 am/i)).not.toBeInTheDocument();
		await user.hover(screen.getByText("0 0 * * SAT/2"));
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		expect(screen.getByRole("tooltip")).toHaveTextContent(
			"0 0 * * SAT/2 (UTC)",
		);
	});

	it("renders a paused cron schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: false,
			schedule: {
				cron: "0 0 * * *",
				timezone: "UTC",
				day_or: false,
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Paused")).toBeInTheDocument();
		const badge = screen.getByText("At 12:00 AM");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent("(Paused)");
	});

	it("renders an interval schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				interval: 3661,
				timezone: "UTC",
				anchor_date: "2024-01-01T00:00:00Z",
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Active")).toBeInTheDocument();
		const badge = screen.getByText("Every 1 hour, 1 minute, 1 second");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent(
			/Every 1 hour, 1 minute, 1 second using .* \(UTC\) as the anchor date/i,
		);
	});

	it("renders a paused interval schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: false,
			schedule: {
				interval: 3661,
				timezone: "UTC",
				anchor_date: "2024-01-01T00:00:00Z",
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Paused")).toBeInTheDocument();
		const badge = screen.getByText("Every 1 hour, 1 minute, 1 second");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent("(Paused)");
	});

	it("renders an rrule schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				rrule: "RRULE:FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR",
				timezone: "UTC",
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Active")).toBeInTheDocument();
		const badge = screen.getByText("Every weekday");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent("Every weekday (UTC)");
	});

	it("renders a paused rrule schedule correctly", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: false,
			schedule: {
				rrule: "RRULE:FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR",
				timezone: "UTC",
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("Paused")).toBeInTheDocument();
		const badge = screen.getByText("Every weekday");
		expect(badge).toBeInTheDocument();
		await user.hover(badge);
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		const tooltip = screen.getByRole("tooltip");
		expect(tooltip).toHaveTextContent("(Paused)");
	});

	it.each([
		"DTSTART:2024-01-01T00:00:00Z\nRRULE:FREQ=DAILY",
		"RRULE:FREQ=DAILY;UNTIL=2025-12-31",
		"RRULE:FREQ=DAILY;UNTIL=20251231t235959z",
		"DTSTART:20240101T000000Z\nRRULE:FREQ=DAILY\nEXDATE:20240102T000000-0500",
		"DTSTART:20240101T000000Z\nRRULE:FREQ=DAILY\nEXDATE:20240102T000000Z",
		"RRULE:FREQ=SECONDLY;INTERVAL=30",
	])(
		"falls back to raw rrule string without lowercasing for %s",
		async (rrule) => {
			const user = userEvent.setup();
			const schedule = {
				id: "test-id",
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				active: true,
				schedule: {
					rrule,
					timezone: "UTC",
				},
			};

			render(<ScheduleBadge schedule={schedule} />);

			expect(screen.getByText("Active")).toBeInTheDocument();
			const badgeText = screen.getByText((_, element) => {
				return element?.tagName === "SPAN" && element.textContent === rrule;
			});
			expect(badgeText).toBeInTheDocument();
			expect(screen.queryByText(/every year/i)).not.toBeInTheDocument();

			await user.hover(badgeText);
			await waitFor(() => {
				expect(screen.getByRole("tooltip")).toBeVisible();
			});
			expect(screen.getByRole("tooltip").textContent).toContain(
				`${rrule} (UTC)`,
			);
		},
	);
});

describe("ScheduleBadgeGroup", () => {
	it("renders a group of schedule badges correctly", () => {
		const schedules = [
			{
				id: "test-id-1",
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				active: true,
				schedule: { cron: "0 0 * * *", timezone: "UTC", day_or: false },
			},
			{
				id: "test-id-2",
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				active: false,
				schedule: { cron: "0 0 * * *", timezone: "UTC", day_or: false },
			},
		];

		render(<ScheduleBadgeGroup schedules={schedules} />);

		expect(screen.getByText("Active")).toBeInTheDocument();
		expect(screen.getByText("Paused")).toBeInTheDocument();
		const badges = screen.getAllByText("At 12:00 AM");
		expect(badges).toHaveLength(2);
	});

	it("collapses a group of schedule badges correctly", async () => {
		const spy = vi
			.spyOn(useIsOverflowingModule, "useIsOverflowing")
			.mockReturnValue(true);
		const user = userEvent.setup();
		const schedules = Array.from({ length: 10 }, () => ({
			id: randUuid(),
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				interval: 3661,
				timezone: "UTC",
				anchor_date: "2024-01-01T00:00:00Z",
			},
		}));

		render(<ScheduleBadgeGroup schedules={schedules} />);

		const collapsedBadge = screen.getByText("10 schedules");
		expect(collapsedBadge).toBeInTheDocument();
		await user.hover(collapsedBadge);

		let badges: HTMLElement[] = [];
		await waitFor(() => {
			badges = screen.getAllByText("Every 1 hour, 1 minute, 1 second");
			expect(badges[0]).toBeVisible();
		});
		expect(badges).toHaveLength(10);
		spy.mockRestore();
	});

	it("shows Active and Paused labels in collapsed hover card for mixed schedules", async () => {
		const spy = vi
			.spyOn(useIsOverflowingModule, "useIsOverflowing")
			.mockReturnValue(true);
		const user = userEvent.setup();
		const schedules = [
			{
				id: randUuid(),
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				active: true,
				schedule: {
					cron: "0 0 * * *",
					timezone: "UTC",
					day_or: false,
				},
			},
			{
				id: randUuid(),
				created: new Date().toISOString(),
				updated: new Date().toISOString(),
				active: false,
				schedule: {
					cron: "0 12 * * *",
					timezone: "UTC",
					day_or: false,
				},
			},
		];

		render(<ScheduleBadgeGroup schedules={schedules} />);

		const collapsedBadge = screen.getByText("2 schedules");
		expect(collapsedBadge).toBeInTheDocument();
		await user.hover(collapsedBadge);

		await waitFor(() => {
			expect(screen.getByText("Active")).toBeVisible();
			expect(screen.getByText("Paused")).toBeVisible();
		});
		spy.mockRestore();
	});
});

describe("ScheduleBadge time format", () => {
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

	it("updates the interval anchor date when the time format changes", async () => {
		const user = userEvent.setup();
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: {
				interval: 3600,
				timezone: "UTC",
				anchor_date: new Date(2024, 0, 15, 13, 30).toISOString(),
			},
		};
		render(<ScheduleBadge schedule={schedule} />);

		await user.hover(screen.getByText("Every 1 hour"));
		await waitFor(() => {
			expect(screen.getByRole("tooltip")).toBeVisible();
		});
		expect(screen.getByRole("tooltip")).toHaveTextContent(
			"Jan 15th, 2024 at 01:30:00 PM",
		);

		changeTimeFormat("24h");

		expect(screen.getByRole("tooltip")).toHaveTextContent(
			"Jan 15th, 2024 at 13:30:00",
		);
		expect(screen.getByRole("tooltip")).not.toHaveTextContent("PM");
	});

	it("describes cron execution times with the selected clock", () => {
		const schedule = {
			id: "test-id",
			created: new Date().toISOString(),
			updated: new Date().toISOString(),
			active: true,
			schedule: { cron: "0 0 * * *", timezone: "UTC", day_or: true },
		};
		render(<ScheduleBadge schedule={schedule} />);

		expect(screen.getByText("At 12:00 AM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("At 00:00")).toBeVisible();
		expect(screen.queryByText("At 12:00 AM")).not.toBeInTheDocument();
	});
});
