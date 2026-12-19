import cronstrue from "cronstrue";
import humanizeDuration from "humanize-duration";
import { rrulestr } from "rrule";
import type { DeploymentSchedule } from "@/api/deployments";
import { divergesFromServerCron } from "@/components/ui/cron-input";
import { intervalToSeconds } from "@/utils";

const getScheduleDescription = ({ schedule }: DeploymentSchedule) => {
	if ("interval" in schedule) {
		return `Every ${humanizeDuration(intervalToSeconds(schedule.interval) * 1_000)}`;
	}
	if ("cron" in schedule) {
		if (divergesFromServerCron(schedule.cron)) {
			return schedule.cron;
		}
		return cronstrue.toString(schedule.cron);
	}
	return rrulestr(schedule.rrule).toText();
};

export const getScheduleTitle = (deploymentSchedule: DeploymentSchedule) => {
	if (deploymentSchedule.slug) {
		return deploymentSchedule.slug;
	}
	const description = getScheduleDescription(deploymentSchedule);
	const { timezone } = deploymentSchedule.schedule;
	return timezone ? `${description}, ${timezone}` : description;
};
