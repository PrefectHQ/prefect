import humanizeDuration from "humanize-duration";
import { rrulestr } from "rrule";
import type { DeploymentSchedule } from "@/api/deployments";
import {
	describeCron,
	divergesFromServerCron,
} from "@/components/ui/cron-input";
import { intervalToSeconds } from "@/utils";
import { getTimeFormatPreference, type TimeFormat } from "@/utils/date";

/**
 * A short description of the schedule. Pass `timeFormat` from
 * `useTimeFormat()` so cron execution times follow the clock preference.
 */
export const getScheduleTitle = (
	deploymentSchedule: DeploymentSchedule,
	timeFormat: TimeFormat = getTimeFormatPreference(),
) => {
	const { schedule } = deploymentSchedule;
	if ("interval" in schedule) {
		return `Every ${humanizeDuration(intervalToSeconds(schedule.interval) * 1_000)}`;
	}
	if ("cron" in schedule) {
		if (divergesFromServerCron(schedule.cron)) {
			return schedule.cron;
		}
		return describeCron(schedule.cron, timeFormat);
	}
	return rrulestr(schedule.rrule).toText();
};
