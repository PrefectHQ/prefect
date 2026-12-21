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
		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		// ASSERT
		const EXPECTED = "Every 1 hour";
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
		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		// ASSERT
		const EXPECTED = "At 1 minutes past the hour";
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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		expect(RESULT).toBe("0 0 * * SAT/2");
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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		expect(RESULT).toBe("59/15 * * * * *");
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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		expect(RESULT).toBe("0 23/6 * * *");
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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		expect(RESULT).toMatch(/every 6 hours/i);
		expect(RESULT).not.toBe("0 */6 * * *");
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
		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		// ASSERT
		const EXPECTED = "every day for 5 times";
		expect(RESULT).toEqual(EXPECTED);
	});

	it("describes cron execution times with the given clock", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				cron: "0 13 * * *",
				timezone: "UTC",
				day_or: true,
			},
		};

		expect(getScheduleTitle(mockDeploymentSchedule, "12h")).toBe("At 01:00 PM");
		expect(getScheduleTitle(mockDeploymentSchedule, "24h")).toBe("At 13:00");
	});
});
