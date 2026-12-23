import { act, render, screen } from "@testing-library/react";
import { createWrapper } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeVariable } from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { VariablesDataTable } from "./data-table";

vi.mock("@/hooks/use-is-overflowing", () => ({
	useIsOverflowing: () => false,
}));

// Simulates the preference being saved in another tab.
const changeTimeFormat = (timeFormat: TimeFormat) => {
	act(() => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
		window.dispatchEvent(
			new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
		);
	});
};

const onVariableEdit = vi.fn();
const onVariableDelete = vi.fn();

describe("VariablesDataTable time format", () => {
	let restoreLocalStorage: () => void;

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
	});

	afterEach(() => {
		restoreLocalStorage();
	});

	it("updates the updated column when the time format changes", () => {
		const variable = createFakeVariable({
			name: "my_variable",
			updated: new Date(2024, 0, 15, 13, 30, 5).toISOString(),
		});

		render(
			<VariablesDataTable
				variables={[variable]}
				currentVariableCount={1}
				pagination={{ pageIndex: 0, pageSize: 10 }}
				onPaginationChange={vi.fn()}
				columnFilters={[]}
				onColumnFiltersChange={vi.fn()}
				sorting="CREATED_DESC"
				onSortingChange={vi.fn()}
				onVariableEdit={onVariableEdit}
				onVariableDelete={onVariableDelete}
			/>,
			{ wrapper: createWrapper() },
		);

		expect(screen.getByText(/1:30:05\sPM/i)).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText(/13:30:05/)).toBeVisible();
		expect(screen.queryByText(/1:30:05\sPM/i)).not.toBeInTheDocument();
	});
});
