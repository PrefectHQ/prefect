import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import type { TimeFormat } from "@/utils/date";
import { CronInput } from "./cron-input";

describe("CronInput", () => {
	const TestCronInput = () => {
		const [value, setValue] = useState("");
		return (
			<CronInput value={value} onChange={(e) => setValue(e.target.value)} />
		);
	};

	it("renders a valid cron message", async () => {
		// SETUP
		const user = userEvent.setup();
		render(<TestCronInput />);

		// TEST
		await user.type(screen.getByRole("textbox"), "* * * * *");

		// ASSERT
		expect(screen.getByText("Every minute")).toBeVisible();
	});

	it("renders a slash-step cron message that matches the server", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "*/15 * * * *");

		expect(screen.getByText(/every 15 minutes/i)).toBeVisible();
	});

	it("renders a cron message for a valid step that stays aligned with the server", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "0 */6 * * *");

		expect(screen.getByText(/every 6 hours/i)).toBeVisible();
		expect(screen.queryByText("Invalid expression")).not.toBeInTheDocument();
	});

	it("renders an invalid cron message for an equal range step", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "0 23-23/6 * * *");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message for a month alias step at the field max", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "0 0 1 DEC/2 *");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message for a day-of-week alias step at the field max", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "0 0 * * SAT/2");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message for six-field cron expressions", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "59/15 * * * * *");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message for a server-diverging step", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "0 23/6 * * *");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message", async () => {
		// SETUP
		const user = userEvent.setup();
		render(<TestCronInput />);

		// TEST
		await user.type(screen.getByRole("textbox"), "abcd");

		// ASSERT
		expect(screen.getByText("Invalid expression")).toBeVisible();
	});

	it("renders an invalid cron message for malformed slash steps", async () => {
		const user = userEvent.setup();
		render(<TestCronInput />);

		await user.type(screen.getByRole("textbox"), "/15 * * * *");

		expect(screen.getByText("Invalid expression")).toBeVisible();
	});
});

describe("CronInput time format", () => {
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

	it("describes execution times with the selected clock", () => {
		render(<CronInput value="0 13 * * *" onChange={() => {}} />);

		expect(screen.getByText("At 01:00 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("At 13:00")).toBeVisible();
	});
});
