import cronstrue from "cronstrue";
import humanizeDuration from "humanize-duration";
import type { DeploymentSchedule } from "@/api/deployments";
import { divergesFromServerCron } from "@/components/ui/cron-input";
import { describeRule } from "@/components/ui/rrule-builder";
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
	return describeRule(schedule.rrule);
};

export const getScheduleTitle = (deploymentSchedule: DeploymentSchedule) => {
	const description = getScheduleDescription(deploymentSchedule);
	const { timezone } = deploymentSchedule.schedule;
	return timezone ? `${description}, ${timezone}` : description;
};
