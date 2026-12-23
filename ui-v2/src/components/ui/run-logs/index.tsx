import { useVirtualizer } from "@tanstack/react-virtual";
import { cva } from "class-variance-authority";
import { isSameDay } from "date-fns";
import { format } from "date-fns-tz";
import { ChevronRight } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import type { components } from "@/api/prefect";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";
import { applyTimeFormat } from "@/utils/date";
import { renderLogMessage, renderLogMessageLines } from "./render-log-message";

type RunLogsProps = {
	logs: components["schemas"]["Log"][];
	taskRun?: components["schemas"]["TaskRun"];
	taskRunNames?: Record<string, string>;
	onBottomReached: () => void;
	virtualize?: boolean;
	className?: string;
};

/**
 * Displays logs from a run in a virtualized list.
 *
 * @param logs - Array of log entries to display
 * @param taskRun - Optional task run information to display with logs
 * @param taskRunNames - Optional map of task run IDs to task run names
 * @param onBottomReached - Callback function triggered when the user scrolls to the bottom of the logs
 *
 */
export const RunLogs = ({
	logs,
	taskRun,
	taskRunNames,
	onBottomReached,
	virtualize = true,
	className,
}: RunLogsProps) => {
	const parentRef = useRef<HTMLDivElement>(null);

	// Use a ref to store logs for stable getItemKey callback
	const logsRef = useRef(logs);
	logsRef.current = logs;

	const getItemKey = useCallback(
		(index: number) => logsRef.current[index]?.id ?? index,
		[],
	);

	const virtualizer = useVirtualizer({
		count: logs.length,
		getScrollElement: () => parentRef.current,
		estimateSize: () => 90,
		overscan: 5,
		getItemKey,
	});

	// Wrap measureElement in a stable callback to prevent infinite re-renders
	const measureElement = useCallback(
		(el: HTMLElement | null) => {
			if (el) {
				virtualizer.measureElement(el);
			}
		},
		[virtualizer],
	);

	const virtualItems = virtualize
		? virtualizer.getVirtualItems()
		: Array.from({ length: logs.length }, (_, i) => ({
				index: i,
				size: 90,
				start: i * 90,
			}));

	const [expandedTracebacks, setExpandedTracebacks] = useState<
		Record<string, boolean>
	>({});

	const toggleTraceback = useCallback((logId: string) => {
		setExpandedTracebacks((current) => ({
			...current,
			[logId]: !current[logId],
		}));
	}, []);

	// Get the last visible item index for stable effect dependency
	const lastVisibleIndex = virtualItems.at(-1)?.index;

	/**
	 * This effect detects when the user has scrolled to the bottom of the logs.
	 * It works by checking if the last visible virtual item is also the last item in the logs array.
	 * When this condition is met, it calls the bottomReached callback to potentially load more logs.
	 */
	useEffect(() => {
		if (lastVisibleIndex === undefined) {
			return;
		}

		if (lastVisibleIndex >= logs.length - 1) {
			onBottomReached();
		}
	}, [logs.length, lastVisibleIndex, onBottomReached]);

	const showDivider = (index: number): boolean => {
		if (index === 0) {
			return true;
		}

		const previous = logs[index - 1];
		const current = logs[index];

		return !isSameDay(previous.timestamp, current.timestamp);
	};

	if (logs.length === 0) {
		return (
			<div className="flex flex-col gap-2 bg-muted p-2 rounded-md font-mono">
				<span className="text-muted-foreground">No logs found</span>
			</div>
		);
	}

	return (
		<div
			ref={parentRef}
			className={cn(
				"bg-muted rounded-md font-mono p-4 overflow-y-auto",
				className,
			)}
			role="log"
		>
			<ol
				className="relative"
				style={{
					height: `${virtualizer.getTotalSize()}px`,
				}}
			>
				{virtualItems.map((virtualRow) => {
					const log = logs[virtualRow.index];
					const shouldShowDivider = showDivider(virtualRow.index);

					return (
						<li
							key={log.id}
							data-index={virtualRow.index}
							ref={measureElement}
							style={{
								position: "absolute",
								top: 0,
								left: 0,
								width: "100%",
								transform: `translateY(${virtualRow.start}px)`,
							}}
						>
							{shouldShowDivider && (
								<LogDivider date={new Date(log.timestamp)} />
							)}
							<RunLogRow
								log={log}
								taskRunName={
									taskRun?.name ??
									(log.task_run_id
										? taskRunNames?.[log.task_run_id]
										: undefined)
								}
								tracebackExpanded={Boolean(expandedTracebacks[log.id])}
								onToggleTraceback={() => toggleTraceback(log.id)}
							/>
						</li>
					);
				})}
			</ol>
		</div>
	);
};

type RunLogRowProps = {
	log: components["schemas"]["Log"];
	taskRunName?: string;
	tracebackExpanded: boolean;
	onToggleTraceback: () => void;
};

const ANSI_SEQUENCE_REGEX = new RegExp(
	`${String.fromCharCode(27)}\\[[\\d;]*m`,
	"g",
);

function stripAnsiSequences(value: string): string {
	return value.replace(ANSI_SEQUENCE_REGEX, "");
}

function isTracebackHeader(line: string): boolean {
	const normalized = stripAnsiSequences(line)
		.trimStart()
		.replace(/^\+\s*/, "")
		.replace(/^\|\s*/, "");
	return (
		normalized.startsWith("Traceback (most recent call last):") ||
		normalized.startsWith("Exception Group Traceback (most recent call last):")
	);
}

function isTracebackFrame(line: string): boolean {
	return /^\s*(?:[|+]\s*)*File ".*", line \d+/.test(stripAnsiSequences(line));
}

function isExceptionSummary(line: string, headerLine: string): boolean {
	const withoutAnsi = stripAnsiSequences(line);
	const normalized = withoutAnsi.trimStart();
	if (normalized.length === 0 || isTracebackHeader(line)) {
		return false;
	}

	const indentation = withoutAnsi.match(/^\s*/)?.[0].length ?? 0;
	const headerIndentation =
		stripAnsiSequences(headerLine).match(/^\s*/)?.[0].length ?? 0;
	if (indentation <= headerIndentation) {
		return true;
	}

	const groupPrefix = withoutAnsi.match(/^\s*\|(\s*)\S/);
	return groupPrefix?.[1]?.length === 1;
}
function getTracebackSummary(message: string) {
	const lines = message.split("\n");
	const headerIndexes = lines.flatMap((line, index) =>
		isTracebackHeader(line) ? [index] : [],
	);
	const tracebackStart = headerIndexes[0];

	if (tracebackStart === undefined) {
		return null;
	}

	const hiddenLineIndexes = new Set<number>();
	const visibleLineIndexes = new Set<number>();

	for (const [sectionIndex, headerIndex] of headerIndexes.entries()) {
		const sectionEnd = headerIndexes[sectionIndex + 1] ?? lines.length;
		let lastFrameIndex = -1;
		let exceptionLineIndex = -1;

		for (let index = headerIndex + 1; index < sectionEnd; index++) {
			const line = lines[index];
			if (isTracebackFrame(line)) {
				lastFrameIndex = index;
				continue;
			}

			if (
				lastFrameIndex !== -1 &&
				isExceptionSummary(line, lines[headerIndex])
			) {
				exceptionLineIndex = index;
				break;
			}
		}

		if (exceptionLineIndex === -1) {
			continue;
		}

		for (let index = headerIndex; index < exceptionLineIndex; index++) {
			hiddenLineIndexes.add(index);
		}
		visibleLineIndexes.add(exceptionLineIndex);

		for (
			let index = exceptionLineIndex + 1;
			index < sectionEnd && !isTracebackHeader(lines[index]);
			index++
		) {
			visibleLineIndexes.add(index);
		}
	}

	if (hiddenLineIndexes.size < 2 || visibleLineIndexes.size === 0) {
		return null;
	}

	return {
		tracebackStart,
		hiddenLineCount: hiddenLineIndexes.size,
		isHiddenLine: (index: number) => hiddenLineIndexes.has(index),
	};
}

const RunLogRow = ({
	log,
	taskRunName,
	tracebackExpanded,
	onToggleTraceback,
}: RunLogRowProps) => {
	const { timeFormat } = useTimeFormat();
	const traceback = getTracebackSummary(log.message);
	const messageLines = renderLogMessageLines(log.message);

	const renderLineRange = (start: number, end: number) => (
		<div>{messageLines.slice(start, end)}</div>
	);

	return (
		<div className="grid grid-cols-[84px_minmax(0,1fr)_150px] gap-2 text-sm py-2">
			<div>
				<LogLevelBadge level={log.level} />
			</div>
			<div className="select-auto whitespace-pre-wrap break-words">
				{traceback ? (
					<div className="flex flex-col gap-1">
						{traceback.tracebackStart > 0 &&
							renderLineRange(0, traceback.tracebackStart)}
						<Button
							type="button"
							variant="ghost"
							size="sm"
							aria-expanded={tracebackExpanded}
							onClick={onToggleTraceback}
							className="h-auto w-fit justify-start gap-1 px-1 py-0 text-xs text-muted-foreground hover:text-foreground"
						>
							<ChevronRight
								className={cn(
									"size-3 transition-transform",
									tracebackExpanded && "rotate-90",
								)}
							/>
							{tracebackExpanded
								? "Hide traceback"
								: `Show traceback (${traceback.hiddenLineCount} lines)`}
						</Button>
						{tracebackExpanded ? (
							renderLineRange(traceback.tracebackStart, messageLines.length)
						) : (
							<div>
								{messageLines.filter(
									(_, index) =>
										index >= traceback.tracebackStart &&
										!traceback.isHiddenLine(index),
								)}
							</div>
						)}
					</div>
				) : (
					renderLogMessage(log.message)
				)}
			</div>
			<div className="text-xs grid grid-cols-1 gap-1 justify-items-end text-muted-foreground truncate">
				<span>{format(log.timestamp, applyTimeFormat("pp", timeFormat))}</span>
				{taskRunName && <span>{taskRunName}</span>}
				<span className="font-bold break-all whitespace-normal">
					{log.name}
				</span>
			</div>
		</div>
	);
};

const logLevelBadgeVariants = cva("gap-1", {
	variants: {
		level: {
			CRITICAL:
				"bg-destructive text-destructive-foreground hover:bg-destructive",
			ERROR: "bg-destructive text-destructive-foreground hover:bg-destructive",
			WARNING:
				"bg-sentiment-warning text-sentiment-warning-foreground hover:bg-sentiment-warning",
			INFO: "bg-primary text-primary-foreground hover:bg-primary",
			DEBUG: "bg-muted text-muted-foreground hover:bg-muted",
			CUSTOM: "bg-muted text-muted-foreground hover:bg-muted",
		} satisfies Record<LogLevel, string>,
	},
});

export const LogLevelBadge = ({ level }: { level: number }) => {
	const levelLabel = logLevelLabel(level);
	return (
		<Badge className={logLevelBadgeVariants({ level: levelLabel })}>
			{levelLabel}
		</Badge>
	);
};

type LogLevel = "CRITICAL" | "ERROR" | "WARNING" | "INFO" | "DEBUG" | "CUSTOM";

function logLevelLabel(level: number): LogLevel {
	const [first] = level.toString();

	switch (first) {
		case "5":
			return "CRITICAL";
		case "4":
			return "ERROR";
		case "3":
			return "WARNING";
		case "2":
			return "INFO";
		case "1":
			return "DEBUG";
		default:
			return "CUSTOM";
	}
}

const LogDivider = ({ date }: { date: Date }) => {
	return (
		<div className="flex flex-row justify-center items-center gap-2">
			<div className="h-[1px] w-full bg-muted-foreground/30" />
			<span className="text-xs text-muted-foreground whitespace-nowrap">
				{format(date, "MMM d, yyyy")}
			</span>
			<div className="h-[1px] w-full bg-muted-foreground/30" />
		</div>
	);
};
