import { act, render, screen } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeTaskRun } from "@/mocks";
import { formatDate, type TimeFormat } from "@/utils/date";
import { TaskRunSection } from "./task-run-section";

describe("TaskRunSection", () => {
	it("renders task run section with created date", () => {
		const created = "2024-01-15T10:30:00.000Z";
		const taskRun = createFakeTaskRun({ created });

		render(<TaskRunSection taskRun={taskRun} />);

		expect(screen.getByText("Task Run")).toBeTruthy();
		expect(screen.getByText("Created")).toBeTruthy();
		expect(
			screen.getByText(formatDate(created, "dateTime", "12h")),
		).toBeTruthy();
	});

	it("renders task run section with last updated date", () => {
		const updated = "2024-01-15T11:30:00.000Z";
		const taskRun = createFakeTaskRun({ updated });

		render(<TaskRunSection taskRun={taskRun} />);

		expect(screen.getByText("Last Updated")).toBeTruthy();
		expect(
			screen.getByText(formatDate(updated, "dateTime", "12h")),
		).toBeTruthy();
	});

	it("renders task run section with tags", () => {
		const taskRun = createFakeTaskRun({ tags: ["tag1", "tag2"] });

		render(<TaskRunSection taskRun={taskRun} />);

		expect(screen.getByText("Tags")).toBeTruthy();
		expect(screen.getByText("tag1")).toBeTruthy();
		expect(screen.getByText("tag2")).toBeTruthy();
	});

	it("renders task run section with no tags", () => {
		const taskRun = createFakeTaskRun({ tags: [] });

		render(<TaskRunSection taskRun={taskRun} />);

		expect(screen.getByText("Tags")).toBeTruthy();
		expect(screen.getByText("None")).toBeTruthy();
	});
});

describe("TaskRunSection time format", () => {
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

	it("updates the created date when the time format changes", () => {
		const taskRun = createFakeTaskRun({
			created: new Date(2024, 0, 15, 13, 30).toISOString(),
		});

		render(<TaskRunSection taskRun={taskRun} />);

		expect(screen.getByText("Jan 15th, 2024 at 01:30 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("Jan 15th, 2024 at 13:30")).toBeVisible();
	});
});
