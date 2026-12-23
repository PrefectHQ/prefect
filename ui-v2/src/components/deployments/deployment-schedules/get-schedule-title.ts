import humanizeDuration from "humanize-duration";
import type { DeploymentSchedule } from "@/api/deployments";
import {
	describeCron,
	divergesFromServerCron,
} from "@/components/ui/cron-input";
import { describeRule } from "@/components/ui/rrule-builder";
import { intervalToSeconds } from "@/utils";
import type { TimeFormat } from "@/utils/date";

const getScheduleDescription = (
	{ schedule }: DeploymentSchedule,
	timeFormat: TimeFormat,
) => {
	if ("interval" in schedule) {
		return `Every ${humanizeDuration(intervalToSeconds(schedule.interval) * 1_000)}`;
	}
	if ("cron" in schedule) {
		if (divergesFromServerCron(schedule.cron)) {
			return schedule.cron;
		}
		return describeCron(schedule.cron, timeFormat);
	}
	return describeRule(schedule.rrule);
};

/**
 * A short description of the schedule. `timeFormat` (from `useTimeFormat()`)
 * is the clock used for cron execution times.
 */
export const getScheduleTitle = (
	deploymentSchedule: DeploymentSchedule,
	timeFormat: TimeFormat,
) => {
	const description = getScheduleDescription(deploymentSchedule, timeFormat);
	const { timezone } = deploymentSchedule.schedule;
	return timezone ? `${description}, ${timezone}` : description;
};
