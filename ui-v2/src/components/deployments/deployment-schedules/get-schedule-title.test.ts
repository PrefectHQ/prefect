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
		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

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

		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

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
		const RESULT = getScheduleTitle(mockDeploymentSchedule, "12h");

		// ASSERT
		const EXPECTED = "every day for 5 times, UTC";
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

		expect(getScheduleTitle(mockDeploymentSchedule, "12h")).toBe(
			"At 01:00 PM, UTC",
		);
		expect(getScheduleTitle(mockDeploymentSchedule, "24h")).toBe(
			"At 13:00, UTC",
		);
	});

	it("distinguishes identical cron schedules by timezone", () => {
		const cronIn = (timezone: string): DeploymentSchedule => ({
			...baseDeploymentSchedule,
			schedule: { cron: "30 2 * * 1-5", timezone, day_or: true },
		});

		expect(getScheduleTitle(cronIn("Europe/Berlin"), "12h")).toBe(
			"At 02:30 AM, Monday through Friday, Europe/Berlin",
		);
		expect(getScheduleTitle(cronIn("America/New_York"), "12h")).toBe(
			"At 02:30 AM, Monday through Friday, America/New_York",
		);
	});

	it("omits the timezone when the schedule has none", () => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: { cron: "30 2 * * 1-5", timezone: null, day_or: true },
		};

		expect(getScheduleTitle(mockDeploymentSchedule, "12h")).toBe(
			"At 02:30 AM, Monday through Friday",
		);
		expect(getScheduleTitle(mockDeploymentSchedule, "24h")).toBe(
			"At 02:30, Monday through Friday",
		);
	});

	it.each([
		"DTSTART:2024-01-01T00:00:00Z\nRRULE:FREQ=DAILY",
		"RRULE:FREQ=DAILY;UNTIL=2025-12-31",
		"RRULE:FREQ=DAILY;UNTIL=20251231t235959z",
		"DTSTART:20240101T000000+00:00\nRRULE:FREQ=DAILY",
		"DTSTART:20240101T000000Z\nRRULE:FREQ=DAILY\nEXDATE:20240102T000000-0500",
		"DTSTART:20240101T000000Z\nRRULE:FREQ=DAILY\nEXDATE:20240102T000000Z",
		"RRULE:FREQ=SECONDLY;INTERVAL=30",
	])("returns the raw rrule string without throwing for %s", (rrule) => {
		const mockDeploymentSchedule: DeploymentSchedule = {
			...baseDeploymentSchedule,
			schedule: {
				rrule,
				timezone: "UTC",
			},
		};

		expect(getScheduleTitle(mockDeploymentSchedule, "12h")).toBe(
			`${rrule}, UTC`,
		);
	});
});
