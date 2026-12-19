import { randRecentDate, randUuid } from "@ngneat/falso";
import { describe, expect, it } from "vitest";
import type { DeploymentSchedule } from "@/api/deployments";
import { getScheduleTitle } from "./get-schedule-title";

describe("getScheduleTitle()", () => {
	const baseDeploymentSchedule = {
		id: randUuid(),
		created: randRecentDate().toISOString(),
		updated: randRecentDate().toISOString(),
		deployment_id: randUuid(),
		active: true,
		max_scheduled_runs: null,
	};

	it("returns an interval formatted title", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				interval: 3600,
				anchor_date: randRecentDate().toISOString(),
				timezone: "UTC",
			},
		};

		// TEST
		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		// ASSERT
		const EXPECTED = "Every 1 hour, UTC";
		expect(RESULT).toEqual(EXPECTED);
	});

	it("returns a cron formatted title", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "1 * * * *",
				timezone: "UTC",
				day_or: true,
			},
		};

		// TEST
		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		// ASSERT
		const EXPECTED = "At 1 minutes past the hour, UTC";
		expect(RESULT).toEqual(EXPECTED);
	});

	it("returns the raw cron string for a diverging alias step", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "0 0 * * SAT/2",
				timezone: "UTC",
				day_or: true,
			},
		};

		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		expect(RESULT).toBe("0 0 * * SAT/2, UTC");
	});

	it("returns the raw cron string for a six-field cron expression", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "59/15 * * * * *",
				timezone: "UTC",
				day_or: true,
			},
		};

		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		expect(RESULT).toBe("59/15 * * * * *, UTC");
	});

	it("returns the raw cron string for a diverging step", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "0 23/6 * * *",
				timezone: "UTC",
				day_or: true,
			},
		};

		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		expect(RESULT).toBe("0 23/6 * * *, UTC");
	});

	it("returns a cron formatted title for an aligned step", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "0 */6 * * *",
				timezone: "UTC",
				day_or: true,
			},
		};

		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		expect(RESULT).toMatch(/every 6 hours/i);
		expect(RESULT).not.toBe("0 */6 * * *, UTC");
	});

	it("returns a rrule formatted title", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				rrule: "FREQ=DAILY;COUNT=5",
				timezone: "UTC",
			},
		};

		// TEST
		const RESULT = getScheduleTitle(mockDeploymentSchedule);

		// ASSERT
		const EXPECTED = "every day for 5 times, UTC";
		expect(RESULT).toEqual(EXPECTED);
	});

	it("distinguishes identical cron schedules by timezone", () => {
		const cronIn = (timezone: string): DeploymentSchedule => ({
			...baseDeploymentSchedule,
			schedule: { cron: "30 2 * * 1-5", timezone, day_or: true },
		});

		expect(getScheduleTitle(cronIn("Europe/Berlin"))).toBe(
			"At 02:30 AM, Monday through Friday, Europe/Berlin",
		);
		expect(getScheduleTitle(cronIn("America/New_York"))).toBe(
			"At 02:30 AM, Monday through Friday, America/New_York",
		);
	});

	it("omits the timezone when the schedule has none", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: { cron: "30 2 * * 1-5", timezone: null, day_or: true },
		};

		expect(getScheduleTitle(mockDeploymentSchedule)).toBe(
			"At 02:30 AM, Monday through Friday",
		);
	});

	it("returns the slug instead of the description when there is one", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			slug: "chicago-schedule",
			schedule: {
				cron: "30 2 * * 1-5",
				timezone: "America/Chicago",
				day_or: true,
			},
		};

		expect(getScheduleTitle(mockDeploymentSchedule)).toBe("chicago-schedule");
	});

	it("falls back to the description when the slug is empty or null", () => {
		const schedule = {
			cron: "30 2 * * 1-5",
			timezone: "America/Chicago",
			day_or: true,
		};
		const EXPECTED = "At 02:30 AM, Monday through Friday, America/Chicago";

		expect(
			getScheduleTitle({ ...baseDeploymentSchedule, slug: null, schedule }),
		).toBe(EXPECTED);
		expect(
			getScheduleTitle({ ...baseDeploymentSchedule, slug: "", schedule }),
		).toBe(EXPECTED);
	});
});
