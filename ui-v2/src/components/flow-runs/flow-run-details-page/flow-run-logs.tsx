import { useQueries, useSuspenseInfiniteQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { buildInfiniteFilterLogsQuery } from "@/api/logs";
import type { components } from "@/api/prefect";
import { buildListTaskRunsQuery } from "@/api/task-runs";
import { RunLogs } from "@/components/ui/run-logs";
import {
	Select,
	SelectContent,
	SelectItem,
	SelectTrigger,
	SelectValue,
} from "@/components/ui/select";
import { useLocalStorage } from "@/hooks/use-local-storage";
import { FlowRunLogsDownloadButton } from "./flow-run-logs-download-button";

const TASK_RUNS_BATCH_SIZE = 200;

type FlowRunLogsProps = {
	flowRun: components["schemas"]["FlowRunResponse"];
	virtualize?: boolean;
};

export const FlowRunLogs = ({
	flowRun,
	virtualize = true,
}: FlowRunLogsProps) => {
	const [levelFilter, setLevelFilter] = useState<number>(0);
	const [sortOrder, setSortOrder] = useLocalStorage<
		"TIMESTAMP_ASC" | "TIMESTAMP_DESC"
	>("prefect-log-sort-order", "TIMESTAMP_ASC");

	const queryOptions = useMemo(
		() => ({
			...buildInfiniteFilterLogsQuery({
				limit: 50,
				sort: sortOrder,
				logs: {
					operator: "and_",
					level: { ge_: levelFilter },
					flow_run_id: { any_: [flowRun.id] },
				},
			}),
			refetchInterval:
				flowRun.state_type === "RUNNING" ? 5000 : (false as const),
		}),
		[levelFilter, sortOrder, flowRun.id, flowRun.state_type],
	);

	const {
		data: logs,
		hasNextPage,
		fetchNextPage,
		isFetchingNextPage,
	} = useSuspenseInfiniteQuery(queryOptions);

	const [resolvedTaskRunNames, setResolvedTaskRunNames] = useState<
		Record<string, string>
	>({});

	const flatLogs = useMemo(() => logs.pages.flat(), [logs.pages]);

	const unresolvedTaskRunIdChunks = useMemo(() => {
		const uniqueIds = Array.from(
			new Set(
				flatLogs
					.map((log) => log.task_run_id)
					.filter(
						(id): id is string =>
							typeof id === "string" &&
							id.length > 0 &&
							!(id in resolvedTaskRunNames),
					),
			),
		).sort();

		const chunks: string[][] = [];
		for (let i = 0; i < uniqueIds.length; i += TASK_RUNS_BATCH_SIZE) {
			chunks.push(uniqueIds.slice(i, i + TASK_RUNS_BATCH_SIZE));
		}
		return chunks;
	}, [flatLogs, resolvedTaskRunNames]);

	const { names: fetchedTaskRunNames } = useQueries({
		queries: unresolvedTaskRunIdChunks.map((chunk) => ({
			...buildListTaskRunsQuery({
				task_runs: {
					operator: "and_",
					id: { any_: chunk },
				},
				limit: chunk.length,
				offset: 0,
				sort: "ID_DESC",
			}),
			refetchInterval:
				flowRun.state_type === "RUNNING" ? 30_000 : (false as const),
		})),
		combine: (results) => {
			const names: Record<string, string> = {};
			for (const result of results) {
				for (const taskRun of result.data ?? []) {
					if (taskRun.name) {
						names[taskRun.id] = taskRun.name;
					}
				}
			}
			return { names };
		},
	});

	useEffect(() => {
		const entries = Object.entries(fetchedTaskRunNames);
		if (entries.length === 0) {
			return;
		}
		setResolvedTaskRunNames((previous) => {
			let changed = false;
			for (const [id, name] of entries) {
				if (previous[id] !== name) {
					changed = true;
					break;
				}
			}
			return changed ? { ...previous, ...fetchedTaskRunNames } : previous;
		});
	}, [fetchedTaskRunNames]);

	const taskRunNames = useMemo(
		() => ({ ...resolvedTaskRunNames, ...fetchedTaskRunNames }),
		[resolvedTaskRunNames, fetchedTaskRunNames],
	);

	const noLogs = logs.pages.length === 1 && logs.pages[0].length === 0;
	let message = "This run did not produce any logs.";
	if (noLogs) {
		if (levelFilter > 0) {
			message = "No logs match your filter criteria";
		} else if (
			flowRun.state_type === "SCHEDULED" &&
			flowRun.state_name === "Scheduled"
		) {
			message = "Run has not yet started. Check back soon for logs.";
		} else if (flowRun.state_type === "RUNNING") {
			message = "Waiting for logs...";
		}
	}

	return (
		<div className="flex flex-col gap-2">
			<div className="flex flex-row gap-2 justify-end">
				<LogLevelFilter
					levelFilter={levelFilter}
					setLevelFilter={setLevelFilter}
				/>
				<LogSortOrder sortOrder={sortOrder} setSortOrder={setSortOrder} />
				<FlowRunLogsDownloadButton flowRun={flowRun} />
			</div>
			{noLogs ? (
				<div className="flex flex-col gap-2 text-center bg-muted p-2 rounded-md">
					<span className="text-muted-foreground">{message}</span>
				</div>
			) : (
				<div className="rounded-md">
					<RunLogs
						logs={flatLogs}
						taskRunNames={taskRunNames}
						onBottomReached={() => {
							if (hasNextPage && !isFetchingNextPage) {
								fetchNextPage().catch((error) => {
									console.error(error);
								});
							}
						}}
						className="max-h-[85vh]"
						virtualize={virtualize}
					/>
				</div>
			)}
		</div>
	);
};

const LEVEL_FILTER_OPTIONS = [
	{ label: "All", value: 0 },
	{ label: "Critical only", value: 50 },
	{ label: "Error and above", value: 40 },
	{ label: "Warning and above", value: 30 },
	{ label: "Info and above", value: 20 },
	{ label: "Debug and above", value: 10 },
] as const;

const LogLevelFilter = ({
	levelFilter,
	setLevelFilter,
}: {
	levelFilter: number;
	setLevelFilter: (level: number) => void;
}) => {
	return (
		<Select
			value={levelFilter.toString()}
			onValueChange={(value) => setLevelFilter(Number(value))}
		>
			<SelectTrigger aria-label="log level filter">
				<span>
					{`Level:
							${
								LEVEL_FILTER_OPTIONS.find(
									(option) => option.value === levelFilter,
								)?.label
							}`}
				</span>
			</SelectTrigger>
			<SelectContent>
				{LEVEL_FILTER_OPTIONS.map((option) => (
					<SelectItem key={option.value} value={option.value.toString()}>
						{option.label}
					</SelectItem>
				))}
			</SelectContent>
		</Select>
	);
};

const LogSortOrder = ({
	sortOrder,
	setSortOrder,
}: {
	sortOrder: "TIMESTAMP_ASC" | "TIMESTAMP_DESC";
	setSortOrder: (sortOrder: "TIMESTAMP_ASC" | "TIMESTAMP_DESC") => void;
}) => (
	<Select
		value={sortOrder}
		onValueChange={(value) =>
			setSortOrder(value as "TIMESTAMP_ASC" | "TIMESTAMP_DESC")
		}
	>
		<SelectTrigger aria-label="log sort order">
			<SelectValue placeholder="Sort log order" />
		</SelectTrigger>
		<SelectContent>
			<SelectItem value="TIMESTAMP_ASC">Oldest to newest</SelectItem>
			<SelectItem value="TIMESTAMP_DESC">Newest to oldest</SelectItem>
		</SelectContent>
	</Select>
);
