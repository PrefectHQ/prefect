import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { mockPointerEvents } from "@tests/utils/browser";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { SortFilter } from "./sort-filter";

describe("FlowRunsDataTable -- SortFilter", () => {
	beforeAll(mockPointerEvents);

	it("returns correct sort filter for Newest to oldest", async () => {
		// Setup
		const user = userEvent.setup();
		const mockOnSelectFn = vi.fn();
		render(<SortFilter value={undefined} onSelect={mockOnSelectFn} />);

		// Test
		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);
		await user.click(screen.getByRole("option", { name: /newest to oldest/i }));

		// Assert
		expect(mockOnSelectFn).toBeCalledWith("START_TIME_DESC");
	});

	it("returns correct sort filter for Oldest to newest", async () => {
		// Setup
		const user = userEvent.setup();
		const mockOnSelectFn = vi.fn();
		render(<SortFilter value={undefined} onSelect={mockOnSelectFn} />);

		// Test
		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);
		await user.click(screen.getByRole("option", { name: /oldest to newest/i }));

		// Assert
		expect(mockOnSelectFn).toBeCalledWith("START_TIME_ASC");
	});

	it("returns correct sort filter for A to Z", async () => {
		// Setup
		const user = userEvent.setup();
		const mockOnSelectFn = vi.fn();
		render(<SortFilter value={undefined} onSelect={mockOnSelectFn} />);

		// Test
		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);
		await user.click(screen.getByRole("option", { name: /a to z/i }));

		// Assert
		expect(mockOnSelectFn).toBeCalledWith("NAME_ASC");
	});

	it("returns correct sort filter for Z to A", async () => {
		// Setup
		const user = userEvent.setup();
		const mockOnSelectFn = vi.fn();
		render(<SortFilter value={undefined} onSelect={mockOnSelectFn} />);

		// Test
		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);
		await user.click(screen.getByRole("option", { name: /z to a/i }));

		// Assert
		expect(mockOnSelectFn).toBeCalledWith("NAME_DESC");
	});

	it.each([
		["Longest to shortest", "DURATION_DESC"],
		["Shortest to longest", "DURATION_ASC"],
	] as const)("returns correct sort filter for %s", async (label, value) => {
		const user = userEvent.setup();
		const mockOnSelectFn = vi.fn();
		render(<SortFilter value={undefined} onSelect={mockOnSelectFn} />);

		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);
		await user.click(screen.getByRole("option", { name: label }));

		expect(mockOnSelectFn).toBeCalledWith(value);
	});

	it.each([
		["DURATION_DESC", "Longest to shortest"],
		["DURATION_ASC", "Shortest to longest"],
	] as const)("displays the label for %s when selected", (value, label) => {
		render(<SortFilter value={value} onSelect={vi.fn()} />);

		expect(screen.getByText(label)).toBeVisible();
	});

	it("shows all sort options in the dropdown", async () => {
		const user = userEvent.setup();
		render(<SortFilter value={undefined} onSelect={vi.fn()} />);

		await user.click(
			screen.getByRole("combobox", { name: /flow run sort order/i }),
		);

		expect(
			screen.getAllByRole("option").map((option) => option.textContent),
		).toEqual([
			"Newest to oldest",
			"Oldest to newest",
			"A to Z",
			"Z to A",
			"Longest to shortest",
			"Shortest to longest",
		]);
	});
});
