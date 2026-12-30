import clsx from "clsx";
import { CronExpressionParser } from "cron-parser";
import { Input, type InputProps } from "@/components/ui/input";
import { useTimeFormat } from "@/hooks/use-time-format";
import type { TimeFormat } from "@/utils/date";
import { describeCron, divergesFromServerCron } from "./utils";

const verifyCronValue = (cronValue: string, timeFormat: TimeFormat) => {
	try {
		CronExpressionParser.parse(cronValue);
		if (divergesFromServerCron(cronValue)) {
			return {
				description: "Invalid expression",
				isCronValid: false,
			};
		}
		return {
			description: describeCron(cronValue, timeFormat),
			isCronValid: true,
		};
	} catch {
		return {
			description: "Invalid expression",
			isCronValid: false,
		};
	}
};

export type CronInputProps = InputProps;
export const CronInput = ({ onChange, ...props }: CronInputProps) => {
	const { timeFormat } = useTimeFormat();
	// Derived from the controlled value on every render so the description
	// follows both the input and the clock preference.
	const { description, isCronValid } = verifyCronValue(
		String(props.value),
		timeFormat,
	);

	return (
		<div className="flex flex-col gap-1">
			<Input {...props} onChange={onChange} />
			<p
				className={clsx(
					"text-sm",
					isCronValid ? "text-muted-foreground" : "text-destructive",
				)}
			>
				{description}
			</p>
		</div>
	);
};
