import { act, render, screen } from "@testing-library/react";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import { createFakeArtifact } from "@/mocks";
import { formatDate, type TimeFormat } from "@/utils/date";
import { ArtifactSection } from "./artifact-section";

describe("ArtifactSection", () => {
	it("renders artifact section with key", () => {
		const artifact = createFakeArtifact({ key: "test-key" });

		render(<ArtifactSection artifact={artifact} />);

		expect(screen.getByText("Artifact")).toBeTruthy();
		expect(screen.getByText("Key")).toBeTruthy();
		expect(screen.getByText("test-key")).toBeTruthy();
	});

	it("renders artifact section with type", () => {
		const artifact = createFakeArtifact({ type: "markdown" });

		render(<ArtifactSection artifact={artifact} />);

		expect(screen.getByText("Type")).toBeTruthy();
		expect(screen.getByText("markdown")).toBeTruthy();
	});

	it("renders artifact section with created date", () => {
		const created = "2024-01-15T10:30:00.000Z";
		const artifact = createFakeArtifact({ created });

		render(<ArtifactSection artifact={artifact} />);

		expect(screen.getByText("Created")).toBeTruthy();
		expect(
			screen.getByText(formatDate(created, "dateTime", "12h")),
		).toBeTruthy();
	});

	it("renders None when key is missing", () => {
		const artifact = createFakeArtifact({ key: null });

		render(<ArtifactSection artifact={artifact} />);

		const noneElements = screen.getAllByText("None");
		expect(noneElements.length).toBeGreaterThan(0);
	});
});

describe("ArtifactSection time format", () => {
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
		const artifact = createFakeArtifact({
			created: new Date(2024, 0, 15, 13, 30).toISOString(),
		});

		render(<ArtifactSection artifact={artifact} />);

		expect(screen.getByText("Jan 15th, 2024 at 01:30 PM")).toBeVisible();

		changeTimeFormat("24h");

		expect(screen.getByText("Jan 15th, 2024 at 13:30")).toBeVisible();
	});
});
