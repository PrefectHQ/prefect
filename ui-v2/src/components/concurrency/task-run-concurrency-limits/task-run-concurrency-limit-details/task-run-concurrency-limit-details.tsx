import React from "react";
import type { TaskRunConcurrencyLimit } from "@/api/task-run-concurrency-limits";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";
import { formatWithTimeFormat, type TimeFormat } from "@/utils/date";

type TaskRunConcurrencyLimitDetailsProps = {
	data: TaskRunConcurrencyLimit;
};

export const TaskRunConcurrencyLimitDetails = ({
	data,
}: TaskRunConcurrencyLimitDetailsProps) => {
	const { timeFormat } = useTimeFormat();
	return (
		<div className="flex flex-col gap-4">
			<dl className="flex flex-col gap-2">
				<dt className="text-muted-foreground">Tag</dt>
				<dd className="text-sm font-medium leading-none">{data.tag}</dd>
			</dl>
			<hr />
			<dl className="flex flex-col gap-2">
				{getKeyValueList(data, timeFormat).map((d) => (
					<React.Fragment key={d.label}>
						<dt className="text-muted-foreground">{d.label}</dt>
						<dd
							className={cn(
								"text-sm font-medium leading-none",
								d.formatType === "date" && "font-mono",
							)}
						>
							{d.value}
						</dd>
					</React.Fragment>
				))}
			</dl>
		</div>
	);
};

const getKeyValueList = (
	data: TaskRunConcurrencyLimit,
	timeFormat: TimeFormat,
) =>
	[
		{
			label: "Concurrency Limit Count",
			value: data.concurrency_limit,
			formatType: "number",
		},
		{
			label: "Concurrency Limit Active Task Run",
			value: data.active_slots?.length ?? "None",
			formatType: "number",
		},
		{
			label: "Concurrency Limit ID",
			value: data.id ?? "None",
			formatType: "number",
		},
		{
			label: "Created",
			value: data.created
				? formatWithTimeFormat(data.created, "yyyy/MM/dd pp", timeFormat)
				: "None",
			formatType: "date",
		},
		{
			label: "Updated",
			value: data.updated
				? formatWithTimeFormat(data.updated, "yyyy/MM/dd pp", timeFormat)
				: "None",
			formatType: "date",
		},
	] as const;
