import { QueryClient } from "@tanstack/react-query";
import {
	createMemoryHistory,
	createRootRoute,
	createRouter,
	RouterProvider,
} from "@tanstack/react-router";
import { act, render, screen } from "@testing-library/react";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { mockInMemoryLocalStorage } from "@tests/utils/browser";
import { HttpResponse, http } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TIME_FORMAT_STORAGE_KEY } from "@/hooks/time-format-store";
import {
	createFakeFlow,
	createFakeFlowRun,
	createFakeSimpleFlowRuns,
} from "@/mocks";
import type { TimeFormat } from "@/utils/date";
import { FlowRunsScatterPlot, FlowRunTooltip } from "./flow-runs-scatter-plot";
import {
	createXAxisTickFormatter,
	formatYAxisTick,
	generateNiceTimeTicks,
} from "./scatter-plot-utils";

describe("FlowRunsScatterPlot", () => {
	it("renders the scatter plot when history data is provided", () => {
		const history = createFakeSimpleFlowRuns(10);

		render(<FlowRunsScatterPlot history={history} />, {
			wrapper: createWrapper(),
		});

		expect(screen.getByTestId("scatter-plot")).toBeInTheDocument();
	});

	it("returns null when history is empty", () => {
		const { container } = render(<FlowRunsScatterPlot history={[]} />, {
			wrapper: createWrapper(),
		});

		expect(container.firstChild).toBeNull();
	});

	it("renders with custom start and end dates", () => {
		const history = createFakeSimpleFlowRuns(5);
		const startDate = new Date("2024-01-01");
		const endDate = new Date("2024-01-31");

		render(
			<FlowRunsScatterPlot
				history={history}
				startDate={startDate}
				endDate={endDate}
			/>,
			{ wrapper: createWrapper() },
		);

		expect(screen.getByTestId("scatter-plot")).toBeInTheDocument();
	});

	it("is hidden on small screens via CSS class", () => {
		const history = createFakeSimpleFlowRuns(3);

		render(<FlowRunsScatterPlot history={history} />, {
			wrapper: createWrapper(),
		});

		const scatterPlot = screen.getByTestId("scatter-plot");
		expect(scatterPlot).toHaveClass("hidden", "md:block");
	});
});

describe("FlowRunTooltip", () => {
	const startTime = new Date(2024, 0, 15, 13, 30, 0);
	let restoreLocalStorage: () => void;

	// Simulates the preference being saved in another tab.
	const changeTimeFormat = (timeFormat: TimeFormat) => {
		act(() => {
			localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify(timeFormat));
			window.dispatchEvent(
				new StorageEvent("storage", { key: TIME_FORMAT_STORAGE_KEY }),
			);
		});
	};

	const renderTooltip = () => {
		const rootRoute = createRootRoute({
			component: () => (
				<FlowRunTooltip
					active
					payload={[
						{
							payload: {
								x: startTime.getTime(),
								y: 60,
								stateType: "COMPLETED",
								id: "flow-run-id",
								duration: 60,
								lateness: 0,
								timestamp: startTime.toISOString(),
							},
						},
					]}
				/>
			),
		});
		const router = createRouter({
			routeTree: rootRoute,
			history: createMemoryHistory({ initialEntries: ["/"] }),
			context: { queryClient: new QueryClient() },
		});

		return render(<RouterProvider router={router} />, {
			wrapper: createWrapper(),
		});
	};

	beforeEach(() => {
		restoreLocalStorage = mockInMemoryLocalStorage();
		server.use(
			http.get(buildApiUrl("/flow_runs/:id"), () =>
				HttpResponse.json(createFakeFlowRun({ id: "flow-run-id" })),
			),
			http.get(buildApiUrl("/flows/:id"), () =>
				HttpResponse.json(createFakeFlow()),
			),
		);
	});

	afterEach(() => {
		restoreLocalStorage();
	});

	it("shows the start time on a 12-hour clock by default", async () => {
		renderTooltip();

		expect(await screen.findByText(/1:30:00\sPM/i)).toBeInTheDocument();
	});

	it("shows the start time on a 24-hour clock when preferred", async () => {
		localStorage.setItem(TIME_FORMAT_STORAGE_KEY, JSON.stringify("24h"));

		renderTooltip();

		expect(await screen.findByText(/13:30:00/)).not.toHaveTextContent(/AM|PM/i);
	});

	it("updates the start time when the time format changes", async () => {
		renderTooltip();
		expect(await screen.findByText(/1:30:00\sPM/i)).toBeInTheDocument();

		changeTimeFormat("24h");

		expect(await screen.findByText(/13:30:00/)).not.toHaveTextContent(/AM|PM/i);
	});
});

describe("formatYAxisTick", () => {
	it("returns '0s' for zero", () => {
		expect(formatYAxisTick(0)).toBe("0s");
	});

	it("formats sub-second values with decimal", () => {
		expect(formatYAxisTick(0.5)).toBe("0.50s");
		expect(formatYAxisTick(0.123)).toBe("0.12s");
	});

	it("formats seconds", () => {
		expect(formatYAxisTick(1)).toBe("1s");
		expect(formatYAxisTick(30)).toBe("30s");
		expect(formatYAxisTick(59)).toBe("59s");
	});

	it("formats minutes", () => {
		expect(formatYAxisTick(60)).toBe("1m");
		expect(formatYAxisTick(120)).toBe("2m");
		expect(formatYAxisTick(3599)).toBe("59m");
	});

	it("formats hours", () => {
		expect(formatYAxisTick(3600)).toBe("1h");
		expect(formatYAxisTick(7200)).toBe("2h");
		expect(formatYAxisTick(86399)).toBe("23h");
	});

	it("formats days", () => {
		expect(formatYAxisTick(86400)).toBe("1d");
		expect(formatYAxisTick(172800)).toBe("2d");
		expect(formatYAxisTick(604800)).toBe("7d");
	});

	it("formats years", () => {
		expect(formatYAxisTick(31536000)).toBe("1y");
		expect(formatYAxisTick(63072000)).toBe("2y");
	});
});

describe("generateNiceTimeTicks", () => {
	it("returns single tick for zero or negative range", () => {
		const start = Date.now();
		expect(generateNiceTimeTicks(start, start, 5)).toEqual([start]);
		expect(generateNiceTimeTicks(start, start - 1000, 5)).toEqual([start]);
	});

	it("generates ticks aligned to second boundaries for short ranges", () => {
		const start = new Date("2024-01-15T12:00:00.000Z").getTime();
		const end = new Date("2024-01-15T12:00:10.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 5);

		expect(ticks.length).toBeGreaterThan(0);
		ticks.forEach((tick) => {
			expect(tick % 1000).toBe(0);
		});
	});

	it("generates ticks aligned to minute boundaries for minute ranges", () => {
		const start = new Date("2024-01-15T12:00:00.000Z").getTime();
		const end = new Date("2024-01-15T12:30:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 5);

		expect(ticks.length).toBeGreaterThan(0);
		ticks.forEach((tick) => {
			expect(tick % (60 * 1000)).toBe(0);
		});
	});

	it("generates ticks aligned to hour boundaries for hour ranges", () => {
		const start = new Date("2024-01-15T00:00:00.000Z").getTime();
		const end = new Date("2024-01-15T12:00:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 5);

		expect(ticks.length).toBeGreaterThan(0);
		ticks.forEach((tick) => {
			const date = new Date(tick);
			expect(date.getMinutes()).toBe(0);
			expect(date.getSeconds()).toBe(0);
		});
	});

	it("generates ticks aligned to day boundaries for multi-day ranges", () => {
		const start = new Date("2024-01-01T00:00:00.000Z").getTime();
		const end = new Date("2024-01-08T00:00:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 5);

		expect(ticks.length).toBeGreaterThan(0);
		ticks.forEach((tick) => {
			const date = new Date(tick);
			expect(date.getHours()).toBe(0);
			expect(date.getMinutes()).toBe(0);
		});
	});

	// These hold in any timezone. CI runs them in UTC, where local and UTC
	// boundaries coincide; run with TZ=Asia/Kolkata or TZ=America/Santiago
	// (DST starts at midnight on 2026-09-06) to exercise the difference.
	it("puts day ticks on local midnight so they are labelled with a date", () => {
		const start = new Date("2026-09-02T14:23:00.000Z").getTime();
		const end = new Date("2026-10-02T14:23:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 10);
		const formatter = createXAxisTickFormatter("12h");

		expect(ticks.length).toBeGreaterThanOrEqual(8);
		ticks.forEach((tick) => {
			expect(new Date(tick).getMinutes()).toBe(0);
			expect(formatter(tick)).not.toMatch(/AM|PM/);
		});
	});

	it("puts multi-hour ticks on local hours divisible by the step", () => {
		const start = new Date("2026-10-01T14:23:00.000Z").getTime();
		const end = new Date("2026-10-02T14:23:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 10);

		expect(ticks.length).toBeGreaterThanOrEqual(8);
		ticks.forEach((tick) => {
			const date = new Date(tick);
			expect(date.getMinutes()).toBe(0);
			expect(date.getHours() % 3).toBe(0);
		});
	});

	// Like the tests above, these hold in any timezone and CI runs them in
	// UTC. Run with TZ=Australia/Lord_Howe, where 02:00 became 02:30 on
	// 2026-10-04, to exercise the half-hour DST change: before the fix only
	// the midnight tick was left.
	it("keeps hour ticks after a half-hour DST change", () => {
		// Lord Howe local midnight to noon on 2026-10-04
		const start = new Date("2026-10-03T13:30:00.000Z").getTime();
		const end = new Date("2026-10-04T01:00:00.000Z").getTime();

		const threeHourTicks = generateNiceTimeTicks(start, end, 10);
		expect(threeHourTicks.length).toBeGreaterThanOrEqual(4);
		for (const tick of threeHourTicks) {
			expect(new Date(tick).getHours() % 3).toBe(0);
		}

		const hourTicks = generateNiceTimeTicks(start, end, 20);
		expect(hourTicks.length).toBeGreaterThanOrEqual(11);
		for (const tick of [...threeHourTicks, ...hourTicks]) {
			expect(new Date(tick).getMinutes()).toBe(0);
			expect(tick).toBeGreaterThanOrEqual(start);
			expect(tick).toBeLessThanOrEqual(end);
		}
	});

	it("returns about the target number of ticks for a 30-day range", () => {
		const start = new Date("2026-09-02T14:23:00.000Z").getTime();
		const end = new Date("2026-10-02T14:23:00.000Z").getTime();
		const ticks = generateNiceTimeTicks(start, end, 10);

		// 3-day steps, not weekly ones, which left only 4 or 5 ticks
		expect(ticks.length).toBeGreaterThanOrEqual(9);
		expect(ticks.length).toBeLessThanOrEqual(11);
	});

	it("returns at least one tick even for very small ranges", () => {
		const start = Date.now();
		const end = start + 100;
		const ticks = generateNiceTimeTicks(start, end, 5);

		expect(ticks.length).toBeGreaterThanOrEqual(1);
	});
});

describe("createXAxisTickFormatter", () => {
	const formatter = createXAxisTickFormatter("12h");

	it("formats milliseconds when crossing millisecond boundary", () => {
		const date = new Date("2024-01-15T12:30:45.123Z");
		const result = formatter(date.getTime());
		expect(result).toBe(".123");
	});

	it("formats seconds when crossing second boundary", () => {
		const date = new Date("2024-01-15T12:30:45.000Z");
		const result = formatter(date.getTime());
		expect(result).toBe(":45");
	});

	it("formats hour:minute when crossing minute boundary", () => {
		const date = new Date("2024-01-15T12:30:00.000Z");
		const result = formatter(date.getTime());
		expect(result).toMatch(/12:30|30/);
	});

	it("formats hour when crossing hour boundary", () => {
		const date = new Date("2024-01-15T12:00:00.000Z");
		const result = formatter(date.getTime());
		expect(result).toMatch(/12|PM|AM|noon/i);
	});

	describe("with a 24-hour clock", () => {
		const formatter = createXAxisTickFormatter("24h");

		afterEach(() => {
			vi.restoreAllMocks();
		});

		it("formats minutes past midnight as 00:mm, not 24:mm", () => {
			const date = new Date(2024, 0, 15, 0, 30);
			// en-US pads the hour ("00:30"), en-GB doesn't ("0:30").
			expect(formatter(date.getTime())).toMatch(/^0?0:30$/);
		});

		// `hour12: false` resolves to the "h24" cycle on some ICU versions
		// (e.g. Node 20 / older Chromium) and renders midnight as "24:30".
		it.each([[new Date(2024, 0, 15, 0, 30)], [new Date(2024, 0, 15, 13, 0)]])(
			"requests the h23 hour cycle instead of hour12: false (%s)",
			(date) => {
				const toLocaleTimeString = vi.spyOn(
					Date.prototype,
					"toLocaleTimeString",
				);
				formatter(date.getTime());
				const options = toLocaleTimeString.mock.calls[0]?.[1];
				expect(options).toMatchObject({ hourCycle: "h23" });
				expect(options?.hour12).toBeUndefined();
			},
		);

		it("formats afternoon hours without AM/PM", () => {
			const date = new Date(2024, 0, 15, 13, 0);
			expect(formatter(date.getTime())).toBe("13");
		});
	});

	describe("with an explicit time format", () => {
		beforeEach(() => {
			vi.spyOn(localStorage, "getItem").mockReturnValue('"12h"');
		});

		afterEach(() => {
			vi.restoreAllMocks();
		});

		it("uses the given time format instead of the saved preference", () => {
			const date = new Date(2024, 0, 15, 13, 0);
			expect(createXAxisTickFormatter("24h")(date.getTime())).toBe("13");
			expect(createXAxisTickFormatter("12h")(date.getTime())).toMatch(
				/^1\sPM$/i,
			);
		});
	});

	describe("with a 12-hour clock preference", () => {
		beforeEach(() => {
			vi.spyOn(localStorage, "getItem").mockReturnValue('"12h"');
		});

		afterEach(() => {
			vi.restoreAllMocks();
		});

		it("formats afternoon hours with AM/PM", () => {
			const date = new Date(2024, 0, 15, 13, 0);
			expect(formatter(date.getTime())).toMatch(/^1\sPM$/i);
		});

		// en-GB defaults to a 24-hour clock, so minute ticks must request the
		// 12-hour clock explicitly to match the hour ticks next to them.
		it("uses the 12-hour clock for minute ticks in a 24-hour locale", () => {
			vi.spyOn(Date.prototype, "toLocaleTimeString").mockImplementation(
				function (this: Date, _locales, options) {
					return new Intl.DateTimeFormat("en-GB", options).format(this);
				},
			);

			const hourTick = formatter(new Date(2024, 0, 15, 13, 0).getTime());
			const minuteTick = formatter(new Date(2024, 0, 15, 13, 30).getTime());

			expect(hourTick).toMatch(/^1\s?pm$/i);
			expect(minuteTick).toMatch(/^1:30\s?pm$/i);
		});
	});

	it("formats weekday and day when crossing day boundary", () => {
		const date = new Date("2024-01-15T00:00:00.000Z");
		const result = formatter(date.getTime());
		expect(result).toMatch(/Mon|15|Jan/i);
	});

	it("formats month when crossing month boundary", () => {
		const date = new Date("2024-06-01T00:00:00.000Z");
		const result = formatter(date.getTime());
		expect(result).toMatch(/June|Jun|Sat|1/i);
	});

	it("formats year when crossing year boundary", () => {
		const date = new Date("2024-01-01T00:00:00.000Z");
		const result = formatter(date.getTime());
		expect(result).toMatch(/2024|January|Jan|Mon|1/i);
	});
});
