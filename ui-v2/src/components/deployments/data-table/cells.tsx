import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { subSeconds } from "date-fns";
import { secondsInWeek } from "date-fns/constants";
import { useCallback, useState } from "react";
import { toast } from "sonner";
import type { DeploymentWithFlow } from "@/api/deployments";
import { buildFilterFlowRunsRelativeQuery } from "@/api/flow-runs";
import { QuickRunParametersDialog } from "@/components/deployments/quick-run-parameters-dialog";
import { useQuickRun } from "@/components/deployments/use-quick-run";
import { Button } from "@/components/ui/button";
import {
	DropdownMenu,
	DropdownMenuContent,
	DropdownMenuItem,
	DropdownMenuLabel,
	DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { FlowRunActivityBarChart } from "@/components/ui/flow-run-activity-bar-graph";
import { Icon } from "@/components/ui/icons";
import useDebounce from "@/hooks/use-debounce";
import { useNow } from "@/hooks/use-now";
import type { CellContext } from "@/lib/tanstack-table";

type ActionsCellProps = CellContext<DeploymentWithFlow, unknown> & {
	onDelete: (deployment: DeploymentWithFlow) => void;
};

export const ActionsCell = ({ row, onDelete }: ActionsCellProps) => {
	const { id, parameters } = row.original;
	const { onQuickRun, isPending, parametersDialogState } = useQuickRun(
		row.original,
	);

	if (!id) return null;

	return (
		<div className="flex flex-row justify-end">
			<DropdownMenu>
				<DropdownMenuTrigger asChild>
					<Button variant="outline" className="size-8 p-0">
						<span className="sr-only">Open menu</span>
						<Icon id="MoreVertical" className="size-4" />
					</Button>
				</DropdownMenuTrigger>
				<DropdownMenuContent
					align="end"
					onClick={(event) => event.stopPropagation()}
				>
					<DropdownMenuLabel>Actions</DropdownMenuLabel>
					<DropdownMenuItem disabled={isPending} onClick={onQuickRun}>
						Quick Run
					</DropdownMenuItem>
					<DropdownMenuItem>
						<Link
							to="/deployments/deployment/$id/run"
							params={{ id }}
							search={{ parameters }}
						>
							Custom Run
						</Link>
					</DropdownMenuItem>

					<DropdownMenuItem
						onClick={() => {
							void navigator.clipboard.writeText(id);
							toast.success("ID copied");
						}}
					>
						Copy ID
					</DropdownMenuItem>
					<DropdownMenuItem>
						<Link to="/deployments/deployment/$id/edit" params={{ id }}>
							Edit
						</Link>
					</DropdownMenuItem>
					<DropdownMenuItem
						variant="destructive"
						onClick={() => onDelete(row.original)}
					>
						Delete
					</DropdownMenuItem>
					<DropdownMenuItem>
						<Link to="/deployments/deployment/$id/duplicate" params={{ id }}>
							Duplicate
						</Link>
					</DropdownMenuItem>
				</DropdownMenuContent>
			</DropdownMenu>
			{parametersDialogState.open && (
				<QuickRunParametersDialog
					deployment={row.original}
					{...parametersDialogState}
				/>
			)}
		</div>
	);
};

const BAR_WIDTH = 8;
const BAR_GAP = 4;

export const ActivityCell = ({
	row,
}: CellContext<DeploymentWithFlow, unknown>) => {
	const [numberOfBars, setNumberOfBars] = useState<number>(0);
	const debouncedNumberOfBars = useDebounce(numberOfBars, 150);

	const chartRef = useCallback((node: HTMLDivElement | null) => {
		if (!node) return;

		const updateBars = () => {
			const chartWidth = node.getBoundingClientRect().width;
			setNumberOfBars(Math.floor(chartWidth / (BAR_WIDTH + BAR_GAP)));
		};

		// Set the initial number of bars based on the chart width
		updateBars();

		// Observe the chart for resize events
		const resizeObserver = new ResizeObserver(updateBars);
		resizeObserver.observe(node);
		return () => {
			// Clean up the observer
			resizeObserver.disconnect();
		};
	}, []);

	const now = useNow({ interval: 60_000 });
	const startDate = subSeconds(now, secondsInWeek);
	// If debouncedNumberOfBars is 0, use numberOfBars for an asymmetric debounce to avoid rendering an empty chart on initial paint.
	const effectiveNumberOfBars = debouncedNumberOfBars || numberOfBars;
	const baseFilter = {
		deployments: {
			operator: "and_" as const,
			id: {
				any_: [row.original.id],
			},
		},
		sort: "START_TIME_DESC" as const,
		limit: effectiveNumberOfBars,
		offset: 0,
	};

	const { data: flowRuns } = useQuery({
		...buildFilterFlowRunsRelativeQuery(baseFilter, "past-7-days", () => {
			const queryNow = new Date();
			const queryStart = subSeconds(queryNow, secondsInWeek);
			return {
				...baseFilter,
				// Bound to the charted window so future scheduled runs don't crowd out recent runs
				flow_runs: {
					operator: "and_",
					start_time: {
						after_: queryStart.toISOString(),
						before_: queryNow.toISOString(),
					},
				},
			};
		}),
		enabled: effectiveNumberOfBars > 0,
		placeholderData: keepPreviousData,
	});

	const { flow, ...deployment } = row.original;
	const enrichedFlowRuns =
		flowRuns?.map((flowRun) => ({
			...flowRun,
			deployment,
			flow,
		})) ?? [];

	return (
		<div className="w-full" ref={chartRef}>
			<FlowRunActivityBarChart
				startDate={startDate}
				endDate={now}
				numberOfBars={effectiveNumberOfBars}
				barWidth={BAR_WIDTH}
				enrichedFlowRuns={enrichedFlowRuns}
				className="h-12 w-full"
				chartId={row.original.id}
			/>
		</div>
	);
};
