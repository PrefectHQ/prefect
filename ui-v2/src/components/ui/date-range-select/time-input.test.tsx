import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { TimeInput } from "./time-input";

describe("TimeInput", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
	});

	afterEach(() => {
		restoreLocalStorage();
	});

	const hour = () => screen.getByRole("combobox", { name: "From hour" });
	const minute = () => screen.getByRole("combobox", { name: "From minute" });
	const period = () => screen.getByRole("combobox", { name: "From AM/PM" });

	describe("on a 12-hour clock", () => {
		it.each([
			["00:15", "12", "AM"],
			["09:05", "09", "AM"],
			["12:15", "12", "PM"],
			["13:30", "01", "PM"],
		])("shows %s as %s %s", (value, expectedHour, expectedPeriod) => {
			render(<TimeInput label="From" value={value} onValueChange={vi.fn()} />);

			expect(hour()).toHaveDisplayValue(expectedHour);
			expect(minute()).toHaveDisplayValue(value.slice(3));
			expect(period()).toHaveDisplayValue(expectedPeriod);
		});

		it.each([
			["00:15", "From AM/PM", "PM", "12:15"],
			["12:15", "From AM/PM", "AM", "00:15"],
			["13:30", "From hour", "12", "12:30"],
			["00:30", "From hour", "11", "11:30"],
			["13:30", "From minute", "05", "13:05"],
		])("changes %s with %s %s to %s", async (value, name, option, expected) => {
			const onValueChange = vi.fn();
			render(
				<TimeInput label="From" value={value} onValueChange={onValueChange} />,
			);

			await userEvent.selectOptions(
				screen.getByRole("combobox", { name }),
				option,
			);

			expect(onValueChange).toHaveBeenCalledWith(expected);
		});
	});

	describe("on a 24-hour clock", () => {
		beforeEach(() => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify("24h"));
		});

		it("shows 0-23 hours and no AM/PM select", () => {
			render(<TimeInput label="From" value="00:15" onValueChange={vi.fn()} />);

			expect(hour()).toHaveDisplayValue("00");
			expect(
				screen.queryByRole("combobox", { name: "From AM/PM" }),
			).not.toBeInTheDocument();
			expect(screen.getAllByRole("option", { name: /^\d+$/ })).toHaveLength(
				24 + 60,
			);
		});

		it("emits the selected hour as is", async () => {
			const onValueChange = vi.fn();
			render(
				<TimeInput label="From" value="00:15" onValueChange={onValueChange} />,
			);

			await userEvent.selectOptions(hour(), "18");

			expect(onValueChange).toHaveBeenCalledWith("18:15");
		});
	});

	it("starts from midnight when no time is set", async () => {
		const onValueChange = vi.fn();
		render(<TimeInput label="From" value="" onValueChange={onValueChange} />);

		expect(hour()).toHaveDisplayValue("--");
		expect(minute()).toHaveDisplayValue("--");
		expect(period()).toHaveDisplayValue("--");

		await userEvent.selectOptions(hour(), "03");

		expect(onValueChange).toHaveBeenCalledWith("03:00");
	});
});
