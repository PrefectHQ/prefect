import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { DateTimePicker } from "./date-time-picker";

describe("DateTimePicker", () => {
	it("aligns the popover to the start of the input", async () => {
		const user = userEvent.setup();
		render(<DateTimePicker value={undefined} onValueChange={vi.fn()} />);
		await user.click(screen.getByRole("button"));
		expect(screen.getByRole("dialog")).toHaveAttribute("data-align", "start");
	});

	it.each([0, 11, 12, 23])(
		"keeps the date when repeatedly selecting AM or PM from hour %i",
		async (hour) => {
			const user = userEvent.setup();
			const onValueChange = vi.fn<(value: string | undefined) => void>();
			render(
				<DateTimePicker
					value={new Date(2026, 9, 28, hour, 25).toISOString()}
					onValueChange={onValueChange}
				/>,
			);
			await user.click(screen.getByRole("button"));

			for (const period of ["PM", "PM", "AM", "AM"]) {
				await user.click(screen.getByRole("button", { name: period }));
				const expected = new Date(
					2026,
					9,
					28,
					(hour % 12) + (period === "PM" ? 12 : 0),
					25,
				);
				expect(new Date(onValueChange.mock.lastCall?.[0] ?? "")).toEqual(
					expected,
				);
				expect(
					screen.getByRole("button", {
						name: new RegExp(
							`10/28/2026 ${String(hour % 12 || 12).padStart(2, "0")}:25 ${period}`,
							"i",
						),
					}),
				).toBeVisible();
			}
		},
	);

	it("able to select a date and time", async () => {
		// Setup
		const MOCK_TIME_ISO = "2025-03-05T00:00:36.787Z";
		const user = userEvent.setup();
		const mockOnValueChange = vi.fn();
		render(
			<DateTimePicker
				value={MOCK_TIME_ISO}
				onValueChange={mockOnValueChange}
				defaultMonth={new Date(2025, 2)}
			/>,
		);

		// Act
		await user.click(
			screen.getByRole("button", { name: /03\/05\/2025 12:00 am/i }),
		);

		await user.click(
			screen.getByRole("button", { name: /thursday, march 13th, 2025/i }),
		);
		await user.keyboard("{Escape}");

		// Assert
		expect(
			screen.getByRole("button", { name: /03\/13\/2025 12:00 am/i }),
		).toBeVisible();
	});
});

describe("DateTimePicker time format", () => {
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

	// The hour column is the only one with a "1" button (minutes go 0, 5, ...).
	const getHourColumn = () => {
		const column = screen.getByRole("button", { name: "1" }).parentElement;
		if (!column) {
			throw new Error("hour column not found");
		}
		return column;
	};

	const getHourLabels = () =>
		within(getHourColumn())
			.getAllByRole("button")
			.map((button) => button.textContent);

	it("keeps the 12-hour label, hours and AM/PM column for 12h", async () => {
		const user = userEvent.setup();
		render(
			<DateTimePicker
				value={new Date(2026, 9, 28, 13, 25).toISOString()}
				onValueChange={vi.fn()}
			/>,
		);

		await user.click(
			screen.getByRole("button", { name: "10/28/2026 01:25 PM" }),
		);

		expect(getHourLabels()).toEqual([
			"12",
			"11",
			"10",
			"9",
			"8",
			"7",
			"6",
			"5",
			"4",
			"3",
			"2",
			"1",
		]);
		expect(screen.getByRole("button", { name: "AM" })).toBeVisible();
		expect(screen.getByRole("button", { name: "PM" })).toBeVisible();
	});

	it("shows the 12-hour placeholder for 12h", () => {
		render(<DateTimePicker value={undefined} onValueChange={vi.fn()} />);

		expect(screen.getByText("MM/DD/YYYY hh:mm aa")).toBeVisible();
	});

	it("shows a 24-hour label, 0-23 hours and no AM/PM column for 24h", async () => {
		changeTimeFormat("24h");
		const user = userEvent.setup();
		render(
			<DateTimePicker
				value={new Date(2026, 9, 28, 13, 25).toISOString()}
				onValueChange={vi.fn()}
			/>,
		);

		await user.click(screen.getByRole("button", { name: "10/28/2026 13:25" }));

		expect(getHourLabels()).toEqual(
			Array.from({ length: 24 }, (_, hour) => String(hour)),
		);
		// The selected hour uses the "default" button variant.
		expect(
			within(getHourColumn()).getByRole("button", { name: "13" }),
		).toHaveClass("bg-primary");
		expect(
			within(getHourColumn()).getByRole("button", { name: "1" }),
		).not.toHaveClass("bg-primary");
		expect(screen.queryByRole("button", { name: "AM" })).toBeNull();
		expect(screen.queryByRole("button", { name: "PM" })).toBeNull();
	});

	it("shows a 24-hour placeholder for 24h", () => {
		changeTimeFormat("24h");
		render(<DateTimePicker value={undefined} onValueChange={vi.fn()} />);

		expect(screen.getByText("MM/DD/YYYY HH:mm")).toBeVisible();
	});

	it("picks an afternoon hour directly on a 24-hour clock", async () => {
		changeTimeFormat("24h");
		const user = userEvent.setup();
		const onValueChange = vi.fn<(value: string | undefined) => void>();
		render(
			<DateTimePicker
				value={new Date(2026, 9, 28, 9, 25).toISOString()}
				onValueChange={onValueChange}
			/>,
		);

		await user.click(screen.getByRole("button", { name: "10/28/2026 09:25" }));
		await user.click(
			within(getHourColumn()).getByRole("button", { name: "15" }),
		);

		const emitted = onValueChange.mock.lastCall?.[0];
		expect(new Date(emitted ?? "")).toEqual(new Date(2026, 9, 28, 15, 25));
		// Still an ISO string, as on a 12-hour clock.
		expect(emitted).toMatch(/^2026-10-28T15:25:00/);
		expect(
			screen.getByRole("button", { name: "10/28/2026 15:25" }),
		).toBeVisible();
	});

	it("follows a preference change while open", async () => {
		const user = userEvent.setup();
		render(
			<DateTimePicker
				value={new Date(2026, 9, 28, 13, 25).toISOString()}
				onValueChange={vi.fn()}
			/>,
		);
		await user.click(
			screen.getByRole("button", { name: "10/28/2026 01:25 PM" }),
		);
		expect(screen.getByRole("button", { name: "PM" })).toBeVisible();

		changeTimeFormat("24h");

		expect(
			screen.getByRole("button", { name: "10/28/2026 13:25" }),
		).toBeInTheDocument();
		expect(getHourLabels()).toHaveLength(24);
		expect(screen.queryByRole("button", { name: "PM" })).toBeNull();

		changeTimeFormat("12h");

		expect(
			screen.getByRole("button", { name: "10/28/2026 01:25 PM" }),
		).toBeInTheDocument();
		expect(getHourLabels()).toHaveLength(12);
	});
});
