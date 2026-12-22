import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { format } from "date-fns";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import {
	type DateRangeSelectValue,
	RichDateRangeSelector,
} from "./rich-date-range-selector";

function Controlled({
	initialValue = null,
	onExternalChange,
}: {
	initialValue?: DateRangeSelectValue;
	onExternalChange?: (v: DateRangeSelectValue) => void;
}) {
	const [val, setVal] = React.useState<DateRangeSelectValue>(initialValue);
	return (
		<RichDateRangeSelector
			value={val}
			onValueChange={(v) => {
				setVal(v);
				onExternalChange?.(v);
			}}
		/>
	);
}

// Simulates the preference being saved in another tab.
const changeTimeFormat = (timeFormat: TimeFormat) => {
	act(() => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
		window.dispatchEvent(
			new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
		);
	});
};

// Type guard to satisfy type-aware lint rules
function isRange(
	value: DateRangeSelectValue,
): value is Extract<DateRangeSelectValue, { type: "range" }> {
	return Boolean(
		value &&
			typeof value === "object" &&
			"type" in value &&
			value.type === "range",
	);
}

describe("RichDateRangeSelector", () => {
	let user: ReturnType<typeof userEvent.setup>;

	async function openDateRangeEditor() {
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(
			await screen.findByRole("button", { name: /Date range/i }),
		);
	}

	async function typeDates(from: string, to: string) {
		const [fromDate, toDate] = Array.from(
			document.querySelectorAll<HTMLInputElement>('input[type="date"]'),
		);
		await user.clear(fromDate);
		await user.type(fromDate, from);
		await user.clear(toDate);
		await user.type(toDate, to);
	}

	async function selectTimePart(name: string, option: string) {
		await user.selectOptions(screen.getByRole("combobox", { name }), option);
	}

	beforeEach(() => {
		// Use fake timers that auto-advance so Radix + userEvent don't stall
		vi.useFakeTimers({ shouldAdvanceTime: true });
		vi.setSystemTime(new Date("2025-01-15T12:34:56.789Z"));
		user = userEvent.setup({
			advanceTimers: vi.advanceTimersByTimeAsync.bind(vi),
		});
	});

	afterEach(() => {
		vi.useRealTimers();
	});

	it("shows placeholder and opens options", async () => {
		const onChange = vi.fn();
		render(<RichDateRangeSelector value={null} onValueChange={onChange} />);
		expect(screen.getByText("Select a time span")).toBeInTheDocument();
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		expect(
			await screen.findByRole("button", { name: /Past hour/i }),
		).toBeInTheDocument();
	});

	it("applies a relative preset (Past hour)", async () => {
		const onChange = vi.fn();
		render(<Controlled onExternalChange={onChange} />);
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(await screen.findByRole("button", { name: /Past hour/i }));
		expect(onChange).toHaveBeenCalled();
		// Placeholder should no longer be visible on the trigger
		expect(screen.queryByText("Select a time span")).not.toBeInTheDocument();
	});

	it("applies Today period", async () => {
		const onChange = vi.fn();
		render(<RichDateRangeSelector value={null} onValueChange={onChange} />);
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(await screen.findByRole("button", { name: /^Today$/ }));
		expect(onChange).toHaveBeenCalledWith({ type: "period", period: "Today" });
	});

	it("relative view filters by query and applies selection", async () => {
		const onChange = vi.fn();
		render(<Controlled onExternalChange={onChange} />);
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(
			await screen.findByRole("button", { name: /Relative time/i }),
		);
		const input = screen.getByPlaceholderText(
			/Relative time \(15m, 1h, 1d, 1w\)/i,
		);
		await user.clear(input);
		await user.type(input, "2h");
		// Choose "Next 2 hours"
		await user.click(
			await screen.findByRole("button", { name: /Next 2 hours/i }),
		);
		expect(onChange).toHaveBeenCalled();
		// Trigger text should reflect selection
		expect(
			screen.getByRole("button", { name: /Next 2 hours/i }),
		).toBeInTheDocument();
	});

	it("range mode allows manual date/time entry and apply", async () => {
		let applied: DateRangeSelectValue = null;
		const onChange = vi.fn((v: DateRangeSelectValue) => {
			applied = v;
		});
		render(<Controlled onExternalChange={onChange} />);
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(
			await screen.findByRole("button", { name: /Date range/i }),
		);

		await typeDates("2025-01-01", "2025-01-02");
		await selectTimePart("From hour", "10");
		await selectTimePart("From minute", "30");
		await selectTimePart("To hour", "12");
		await selectTimePart("To minute", "00");
		await selectTimePart("To AM/PM", "PM");

		await user.click(screen.getByRole("button", { name: /^Apply$/ }));
		expect(onChange).toHaveBeenCalled();
		const value = applied;
		if (!isRange(value)) throw new Error("Expected range value");
		expect(onChange).toHaveBeenLastCalledWith({
			type: "range",
			startDate: new Date(2025, 0, 1, 10, 30),
			endDate: new Date(2025, 0, 2, 12, 0),
		});
		// Applied; popover closed and placeholder removed
		expect(screen.queryByText("Select a time span")).not.toBeInTheDocument();
	});

	it.each(["Date range", "Around a time"])(
		"keeps the current value when cancelling %s",
		async (mode) => {
			const onChange = vi.fn();
			render(
				<Controlled
					initialValue={{ type: "span", seconds: -604800 }}
					onExternalChange={onChange}
				/>,
			);
			await user.click(screen.getByRole("button", { name: /Past 7 days/i }));
			await user.click(await screen.findByRole("button", { name: mode }));
			await user.click(screen.getByRole("button", { name: /^Cancel$/ }));

			expect(onChange).not.toHaveBeenCalled();
			expect(
				screen.getByRole("button", { name: /Past 7 days/i }),
			).toBeVisible();
		},
	);

	it("Now buttons set the respective endpoint to the current minute", async () => {
		let value: DateRangeSelectValue = null;
		const onChange = vi.fn((v: DateRangeSelectValue) => {
			value = v;
		});
		render(<RichDateRangeSelector value={value} onValueChange={onChange} />);
		await user.click(
			screen.getByRole("button", { name: /select a time span/i }),
		);
		await user.click(
			await screen.findByRole("button", { name: /Date range/i }),
		);

		// Click the two Now buttons
		const nowButtons = screen.getAllByRole("button", { name: /^Now$/ });
		await user.click(nowButtons[0]);
		await user.click(nowButtons[1]);

		const now = new Date();
		for (const label of ["From", "To"]) {
			expect(
				screen.getByRole("combobox", { name: `${label} hour` }),
			).toHaveDisplayValue(format(now, "hh"));
			expect(
				screen.getByRole("combobox", { name: `${label} minute` }),
			).toHaveDisplayValue(format(now, "mm"));
			expect(
				screen.getByRole("combobox", { name: `${label} AM/PM` }),
			).toHaveDisplayValue(format(now, "a"));
		}
	});

	it("clear button clears value when clearable", async () => {
		let value: DateRangeSelectValue = { type: "period", period: "Today" };
		const onChange = vi.fn((v: DateRangeSelectValue) => {
			value = v;
		});
		render(
			<RichDateRangeSelector
				value={value}
				onValueChange={onChange}
				clearable
			/>,
		);
		const clearBtn = screen.getByRole("button", { name: /clear date range/i });
		await user.click(clearBtn);
		expect(onChange).toHaveBeenCalledWith(null);
	});

	it("previous/next buttons enable/disable appropriately with min/max", async () => {
		// Start with Past day selection
		let value: DateRangeSelectValue = { type: "span", seconds: -86400 };
		const min = new Date("2025-01-14T00:00:00"); // Going previous would be before this
		const max = new Date("2025-01-20T23:59:59");
		const onChange = vi.fn((v: DateRangeSelectValue) => {
			value = v;
		});
		render(
			<RichDateRangeSelector
				value={value}
				onValueChange={onChange}
				min={min}
				max={max}
			/>,
		);
		const prev = screen.getByRole("button", { name: /previous range/i });
		const next = screen.getByRole("button", { name: /next range/i });

		// With min near, going previous should be disabled; next enabled
		expect(prev).toBeDisabled();
		expect(next).not.toBeDisabled();

		// Clicking next should produce a range value (span transforms to range for stepping)
		await user.click(next);
		expect(onChange).toHaveBeenCalled();
		if (value && typeof value === "object" && "type" in value) {
			expect(value.type).toBe("range");
		} else {
			throw new Error("Expected range value");
		}
	});

	describe("time format", () => {
		let restoreLocalStorage: () => void;

		beforeEach(() => {
			restoreLocalStorage = mockInMemoryLocalStorage();
		});

		afterEach(() => {
			restoreLocalStorage();
		});

		it("updates a date range label when the time format changes", () => {
			render(
				<RichDateRangeSelector
					value={{
						type: "range",
						startDate: new Date(2025, 0, 10, 13, 30),
						endDate: new Date(2025, 0, 11, 15, 45),
					}}
					onValueChange={vi.fn()}
				/>,
			);

			expect(
				screen.getByText("Jan 10th at 01:30 PM - Jan 11th at 03:45 PM"),
			).toBeVisible();

			changeTimeFormat("24h");

			expect(
				screen.getByText("Jan 10th at 13:30 - Jan 11th at 15:45"),
			).toBeVisible();

			changeTimeFormat("12h");

			expect(
				screen.getByText("Jan 10th at 01:30 PM - Jan 11th at 03:45 PM"),
			).toBeVisible();
		});

		it("updates an around label when the time format changes", () => {
			render(
				<RichDateRangeSelector
					value={{
						type: "around",
						date: new Date(2025, 0, 10, 13, 30),
						quantity: 2,
						unit: "hour",
					}}
					onValueChange={vi.fn()}
				/>,
			);

			expect(
				screen.getByText("2 hours around Jan 10th, 2025 at 01:30 PM"),
			).toBeVisible();

			changeTimeFormat("24h");

			expect(
				screen.getByText("2 hours around Jan 10th, 2025 at 13:30"),
			).toBeVisible();
		});

		it("shows and edits times on a 24-hour clock when preferred", async () => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify("24h"));
			render(<Controlled />);
			await openDateRangeEditor();
			await typeDates("2025-01-10", "2025-01-11");

			await selectTimePart("From hour", "13");
			await selectTimePart("From minute", "30");
			await selectTimePart("To hour", "15");
			await selectTimePart("To minute", "45");

			expect(
				screen.getByRole("combobox", { name: "From hour" }),
			).toHaveDisplayValue("13");
			expect(
				screen.getByRole("combobox", { name: "To hour" }),
			).toHaveDisplayValue("15");
			expect(
				screen.queryByRole("combobox", { name: "From AM/PM" }),
			).not.toBeInTheDocument();
			expect(
				screen.queryByRole("combobox", { name: "To AM/PM" }),
			).not.toBeInTheDocument();

			await user.click(screen.getByRole("button", { name: /^Apply$/ }));

			expect(
				screen.getByText("Jan 10th at 13:30 - Jan 11th at 15:45"),
			).toBeVisible();
		});

		it("shows and edits times on a 12-hour clock by default", async () => {
			render(<Controlled />);
			await openDateRangeEditor();
			await typeDates("2025-01-10", "2025-01-11");

			await selectTimePart("From hour", "01");
			await selectTimePart("From minute", "30");
			await selectTimePart("From AM/PM", "PM");
			await selectTimePart("To hour", "03");
			await selectTimePart("To minute", "45");
			await selectTimePart("To AM/PM", "PM");

			expect(
				screen.getByRole("combobox", { name: "From hour" }),
			).toHaveDisplayValue("01");
			expect(
				screen.getByRole("combobox", { name: "From AM/PM" }),
			).toHaveDisplayValue("PM");

			await user.click(screen.getByRole("button", { name: /^Apply$/ }));

			expect(
				screen.getByText("Jan 10th at 01:30 PM - Jan 11th at 03:45 PM"),
			).toBeVisible();
		});

		it("switches the editor's clock when the time format changes", async () => {
			render(<Controlled />);
			await openDateRangeEditor();
			await typeDates("2025-01-10", "2025-01-11");
			await selectTimePart("From hour", "01");
			await selectTimePart("From AM/PM", "PM");

			expect(
				screen.getByRole("combobox", { name: "From hour" }),
			).toHaveDisplayValue("01");

			changeTimeFormat("24h");

			expect(
				screen.getByRole("combobox", { name: "From hour" }),
			).toHaveDisplayValue("13");
			expect(
				screen.queryByRole("combobox", { name: "From AM/PM" }),
			).not.toBeInTheDocument();
		});
	});
});
