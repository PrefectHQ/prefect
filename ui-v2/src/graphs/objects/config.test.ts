import { afterEach, describe, expect, it, vi } from "vitest";
import type { RunGraphConfig } from "@/graphs/models/RunGraph";
import {
	setConfig,
	startConfig,
	stopConfig,
	waitForConfig,
} from "@/graphs/objects/config";

const minimalConfig: RunGraphConfig = {
	runId: "run-id",
	fetch: vi.fn(),
	theme: "dark",
};

describe("run graph config", () => {
	afterEach(() => {
		stopConfig();
	});

	it("defaults to a 12-hour clock when timeFormat is omitted", async () => {
		startConfig(minimalConfig);

		expect((await waitForConfig()).timeFormat).toBe("12h");
	});

	it("uses the given timeFormat and follows later updates", async () => {
		startConfig({ ...minimalConfig, timeFormat: "24h" });
		const config = await waitForConfig();
		expect(config.timeFormat).toBe("24h");

		setConfig({ ...minimalConfig, timeFormat: "12h" });
		expect(config.timeFormat).toBe("12h");
	});
});
