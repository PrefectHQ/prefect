import { render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createFakeLog } from "@/mocks";
import { RunLogs } from ".";

describe("RunLogs time format", () => {
	afterEach(() => {
		vi.restoreAllMocks();
	});

	it("displays the log time on a 12-hour clock by default", () => {
		const log = createFakeLog({ timestamp: "2021-01-01T00:00:00.000Z" });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("12:00:00 AM")).toBeVisible();
	});

	it("displays the log time on a 24-hour clock when preferred", () => {
		vi.spyOn(localStorage, "getItem").mockReturnValue('"24h"');
		const log = createFakeLog({ timestamp: "2021-01-01T00:00:00.000Z" });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("00:00:00")).toBeVisible();
	});
});
