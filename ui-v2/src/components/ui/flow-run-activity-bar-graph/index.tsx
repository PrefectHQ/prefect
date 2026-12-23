import { Link, useNavigate } from "@tanstack/react-router";
import { cva } from "class-variance-authority";
import { scaleSymlog } from "d3-scale";
import { formatDistanceStrict } from "date-fns";
import { Calendar, ChevronRight, Clock } from "lucide-react";
import type { CSSProperties, ReactNode, RefObject } from "react";
import {
	useCallback,
	useContext,
	useEffect,
	useLayoutEffect,
	useMemo,
	useRef,
	useState,
} from "react";
import { Bar, BarChart, Cell, type TooltipContentProps } from "recharts";
import { isRunningState } from "@/api/flow-runs/state-utilities";
import type { components } from "@/api/prefect";
import { DeploymentIconText } from "@/components/deployments/deployment-icon-text";
import { ChartContainer, ChartTooltip } from "@/components/ui/chart";
import { useTimeFormat } from "@/hooks/use-time-format";
import { cn } from "@/utils";
import { formatWithTimeFormat } from "@/utils/date";
import {
	Card,
	CardContent,
	CardDescription,
	CardHeader,
	CardTitle,
} from "../card";
import { StateBadge } from "../state-badge";
import { TagBadgeGroup } from "../tag-badge-group";
import { FlowRunActivityBarGraphTooltipContext } from "./context";
import { useStickyHoverTarget } from "./use-sticky-hover-target";
import { organizeFlowRunsWithGaps } from "./utils";

type CustomShapeProps = {
	x?: number;
	y?: number;
	width?: number;
	height?: number;
	radius?: number[];
	role?: string;
	flowRun?: EnrichedFlowRun;
	onNavigate?: (flowRunId: string) => void;
};

const barVariants = cva("gap-1 z-1", {
	variants: {
		state: {
			COMPLETED: "fill-state-completed-500",
			FAILED: "fill-state-failed-500",
			RUNNING: "fill-state-running-500",
			CANCELLED: "fill-state-cancelled-500",
			CANCELLING: "fill-state-cancelling-500",
			CRASHED: "fill-state-crashed-500",
			PAUSED: "fill-state-paused-500",
			PENDING: "fill-state-pending-500",
			SCHEDULED: "fill-state-scheduled-500",
			NONE: "fill-state-cancelled-100",
		} satisfies Record<components["schemas"]["StateType"] | "NONE", string>,
	},
	defaultVariants: {
		state: "NONE",
	},
});

const CustomBar = (props: CustomShapeProps) => {
	const minHeight = 8; // Minimum height for zero values
	const {
		x = 0,
		y = 0,
		width = 0,
		height = minHeight,
		radius = [0, 0, 0, 0],
		role,
		flowRun,
		onNavigate,
	} = props;
	const flowRunId = flowRun?.id;
	const effectiveHeight = Math.max(height, minHeight);
	// Shift the bar up if we're inflating its height, so it still rests on the baseline
	const yPosition = y + (height - effectiveHeight);
	const bar = (
		<rect
			data-testid={`bar-rect-${flowRun?.id}`}
			x={x}
			y={yPosition}
			width={width}
			height={effectiveHeight}
			rx={radius[0]}
			ry={radius[0]}
			className={barVariants({ state: flowRun?.state_type })}
		/>
	);

	return (
		<g role={role}>
			{flowRunId ? (
				<Link
					to="/runs/flow-run/$id"
					params={{ id: flowRunId }}
					aria-label={`Open flow run ${flowRun?.name ?? flowRunId}`}
					data-row-click-ignore="true"
					className="cursor-pointer"
					onKeyDown={(event) => {
						const isUnmodifiedEnter =
							event.key === "Enter" &&
							!event.ctrlKey &&
							!event.metaKey &&
							!event.altKey &&
							!event.shiftKey;
						if (event.key === " " || isUnmodifiedEnter) {
							event.preventDefault();
							onNavigate?.(flowRunId);
						}
					}}
				>
					{bar}
				</Link>
			) : (
				bar
			)}
		</g>
	);
};

type EnrichedFlowRun = components["schemas"]["FlowRunResponse"] & {
	deployment?: components["schemas"]["DeploymentResponse"];
	flow?: components["schemas"]["Flow"];
};

/** Running flow runs have no `total_run_time` yet, so use the estimate. */
const getRunDuration = (flowRun: EnrichedFlowRun) =>
	(isRunningState(flowRun.state_type)
		? flowRun.estimated_run_time
		: flowRun.total_run_time) ?? 0;

const TOOLTIP_LEAVE_DELAY = 200;

/**
 * Custom hook to manage tooltip active state with a delayed hide effect and coordinate between multiple tooltips.
 * Only one tooltip can be active at a time, controlled by the holder ID.
 *
 * @param chartId - Unique identifier for the chart instance to coordinate with other charts
 * @param initialValue - Initial active state of the tooltip (default: undefined)
 * @param leaveDelay - Delay in milliseconds before hiding the tooltip after becoming inactive (default: 200ms)
 * @returns A tuple containing the visible state, a setter for pointer-driven
 *          interaction, an immediate dismiss function, and the current
 *          interaction state. The visible state is false after dismissal or
 *          when another chart takes control.
 */
const useIsTooltipActive = (
	chartId?: string,
	initialValue: boolean | undefined = undefined,
	leaveDelay = TOOLTIP_LEAVE_DELAY,
) => {
	const [internalValue, setInternalValue] = useState<boolean | undefined>(
		initialValue,
	);
	const [externalValue, setExternalValue] = useState<boolean | undefined>(
		initialValue,
	);
	const { currentHolder, takeCurrentHolder, releaseCurrentHolder } = useContext(
		FlowRunActivityBarGraphTooltipContext,
	);

	useEffect(() => {
		if (currentHolder && chartId !== currentHolder) {
			setExternalValue(false);
		} else if (internalValue === false) {
			setExternalValue(false);
			if (chartId) {
				releaseCurrentHolder(chartId);
			}
		} else if (internalValue) {
			if (chartId) {
				takeCurrentHolder(chartId);
			}
			setExternalValue(true);
		} else {
			const timer = setTimeout(() => {
				setExternalValue(undefined);
				if (chartId) {
					releaseCurrentHolder(chartId);
				}
			}, leaveDelay);
			return () => clearTimeout(timer);
		}
	}, [
		internalValue,
		leaveDelay,
		chartId,
		currentHolder,
		takeCurrentHolder,
		releaseCurrentHolder,
	]);

	const dismiss = useCallback(() => {
		setInternalValue(false);
		setExternalValue(false);
		if (chartId) {
			releaseCurrentHolder(chartId);
		}
	}, [chartId, releaseCurrentHolder]);

	return [externalValue, setInternalValue, dismiss, internalValue] as const;
};

/**
 * Provider component for FlowRunActivityBarGraphTooltipContext.
 * Manages tooltip state across multiple charts by tracking which chart is currently displaying a tooltip.
 */
export const FlowRunActivityBarGraphTooltipProvider = ({
	children,
}: {
	children: ReactNode;
}) => {
	const [currentHolder, setCurrentHolder] = useState<string | undefined>(
		undefined,
	);

	const takeCurrentHolder = useCallback((holder: string) => {
		setCurrentHolder(holder);
	}, []);

	const releaseCurrentHolder = useCallback(
		(holder: string) => {
			if (currentHolder === holder) {
				setCurrentHolder(undefined);
			}
		},
		[currentHolder],
	);

	return (
		<FlowRunActivityBarGraphTooltipContext.Provider
			value={{ currentHolder, takeCurrentHolder, releaseCurrentHolder }}
		>
			{children}
		</FlowRunActivityBarGraphTooltipContext.Provider>
	);
};

type FlowRunActivityBarChartProps = {
	chartId?: string;
	enrichedFlowRuns: EnrichedFlowRun[];
	startDate: Date;
	endDate: Date;
	className?: string;
	barWidth?: number;
	barGap?: number;
	numberOfBars: number;
};

export const FlowRunActivityBarChart = ({
	chartId,
	enrichedFlowRuns,
	startDate,
	endDate,
	barWidth = 8,
	numberOfBars,
	className,
}: FlowRunActivityBarChartProps) => {
	const [
		isTooltipActive,
		setIsTooltipActive,
		dismissTooltip,
		interactionState,
	] = useIsTooltipActive(chartId);
	const chartRef = useRef<HTMLDivElement>(null);
	const navigate = useNavigate();
	const navigateToFlowRun = useCallback(
		(flowRunId: string) => {
			void navigate({
				to: "/runs/flow-run/$id",
				params: { id: flowRunId },
			});
		},
		[navigate],
	);

	// Cap flow runs to prevent crash when there are more runs than bars.
	// The chart can only display one run per bar, so we take the first N runs
	// (which are typically the most recent due to query sort order).
	const cappedFlowRuns = enrichedFlowRuns.slice(0, numberOfBars);

	const buckets = organizeFlowRunsWithGaps(
		cappedFlowRuns,
		startDate,
		endDate,
		numberOfBars,
	);

	// Calculate max duration for scaling
	const maxDuration = useMemo(() => {
		return cappedFlowRuns.reduce((max, flowRun) => {
			const duration = getRunDuration(flowRun);
			return duration > max ? duration : max;
		}, 0);
	}, [cappedFlowRuns]);

	// Create symlog scale for logarithmic scaling that handles zero values gracefully
	// This matches the Vue implementation's use of d3's scaleSymlog
	const yScale = useMemo(() => {
		const scale = scaleSymlog();
		scale.domain([0, maxDuration]);
		// Range is normalized to [0, 1] since recharts handles the actual pixel scaling
		scale.range([0, 1]);
		return scale;
	}, [maxDuration]);

	const data = buckets.map((flowRun, index) => {
		const rawValue = flowRun ? getRunDuration(flowRun) : 0;
		// Apply symlog scale to the value, then multiply by maxDuration to preserve
		// the relative scale that recharts expects
		const scaledValue = maxDuration > 0 ? yScale(rawValue) * maxDuration : 0;
		return {
			value: scaledValue,
			id: flowRun?.id ?? `empty-${index}`,
			stateType: flowRun?.state_type,
			flowRun,
		};
	});

	return (
		<ChartContainer
			ref={chartRef}
			config={{
				inactivity: {
					color: "var(--muted-foreground)",
				},
			}}
			className={cn("relative", className, isTooltipActive && "z-20")}
		>
			<BarChart
				data={data}
				margin={{ top: 0, right: 0, bottom: 0, left: 0 }}
				barSize={barWidth}
				onMouseMove={(_state, event) => {
					// Tooltip content is rendered inside Recharts' wrapper, so its mouse
					// events also reach this handler. Only movement over the plot should
					// release a pinned tooltip.
					if (event.target instanceof SVGElement) {
						setIsTooltipActive(true);
					}
				}}
				onMouseLeave={() => {
					setIsTooltipActive(undefined);
				}}
			>
				<ChartTooltip
					content={
						<FlowRunTooltip
							chartRef={chartRef}
							flowRuns={cappedFlowRuns}
							onDismiss={dismissTooltip}
							onInteractionChange={setIsTooltipActive}
							interactionState={interactionState}
						/>
					}
					isAnimationActive={false}
					active={isTooltipActive}
					// Allows the tooltip to react to mouse events
					wrapperStyle={{ pointerEvents: "auto" }}
				/>
				<Bar
					dataKey="value"
					shape={<CustomBar onNavigate={navigateToFlowRun} />}
					radius={[5, 5, 5, 5]}
					onMouseEnter={() => setIsTooltipActive(true)}
					onMouseLeave={() => setIsTooltipActive(undefined)}
					isAnimationActive={false}
				>
					{data.map((entry) => (
						<Cell key={`cell-${entry.id}`} role="graphics-symbol" />
					))}
				</Bar>
			</BarChart>
		</ChartContainer>
	);
};

FlowRunActivityBarChart.displayName = "FlowRunActivityBarChart";

type FlowRunTooltipProps = Partial<TooltipContentProps<number, string>> & {
	chartRef: RefObject<HTMLDivElement | null>;
	flowRuns: EnrichedFlowRun[];
	onDismiss: () => void;
	onInteractionChange: (activity: boolean | undefined) => void;
	interactionState: boolean | undefined;
};

type HoveredFlowRun = {
	flowRun: EnrichedFlowRun;
	x: number;
	y: number;
};

const getHoveredFlowRun = (
	payload: FlowRunTooltipProps["payload"],
	coordinate: FlowRunTooltipProps["coordinate"],
): HoveredFlowRun | undefined => {
	const firstPayloadItem = payload?.[0] as { payload?: unknown } | undefined;
	const nestedPayload: unknown = firstPayloadItem?.payload;
	if (
		!nestedPayload ||
		typeof nestedPayload !== "object" ||
		!("flowRun" in nestedPayload)
	) {
		return undefined;
	}
	const flowRun = nestedPayload.flowRun as EnrichedFlowRun | undefined;
	if (
		!flowRun?.id ||
		coordinate?.x === undefined ||
		coordinate.y === undefined
	) {
		return undefined;
	}
	return { flowRun, x: coordinate.x, y: coordinate.y };
};

const getHoveredFlowRunKey = ({ flowRun }: HoveredFlowRun) => flowRun.id;

const FlowRunTooltip = ({
	payload,
	active,
	coordinate,
	chartRef,
	flowRuns,
	onDismiss,
	onInteractionChange,
	interactionState,
}: FlowRunTooltipProps) => {
	const ref = useRef<HTMLDivElement>(null);
	const [style, setStyle] = useState<CSSProperties>({ visibility: "hidden" });
	const [isCardHovered, setIsCardHovered] = useState(false);
	const { timeFormat } = useTimeFormat();
	const hoveredFlowRun = active
		? getHoveredFlowRun(payload, coordinate)
		: undefined;

	// Keep showing the originally hovered run while the cursor travels across
	// neighboring bars toward the tooltip, and freeze it once the cursor is inside.
	// `active` is `false` after an explicit dismissal or when another chart owns
	// the shared tooltip, so this target must disappear immediately.
	const { target, pin, unpin } = useStickyHoverTarget(
		hoveredFlowRun,
		getHoveredFlowRunKey,
		{ enabled: active !== false },
	);
	const targetKey = target ? getHoveredFlowRunKey(target) : undefined;
	const flowRun = target
		? flowRuns.find((flowRun) => flowRun.id === target.flowRun.id)
		: undefined;
	const deferredUnpinRef = useRef<ReturnType<typeof setTimeout> | undefined>(
		undefined,
	);
	const { x, y } = target ?? {};
	const cancelDeferredUnpin = useCallback(() => {
		if (deferredUnpinRef.current !== undefined) {
			clearTimeout(deferredUnpinRef.current);
			deferredUnpinRef.current = undefined;
		}
	}, []);
	const dismissTooltip = useCallback(() => {
		cancelDeferredUnpin();
		setIsCardHovered(false);
		onDismiss();
	}, [cancelDeferredUnpin, onDismiss]);

	useEffect(() => {
		return cancelDeferredUnpin;
	}, [cancelDeferredUnpin]);

	useEffect(() => {
		cancelDeferredUnpin();
		if (
			active === false ||
			interactionState === false ||
			targetKey === undefined
		) {
			unpin();
			return;
		}
		if (isCardHovered) {
			pin();
			return;
		}
		if (interactionState === true) {
			unpin();
			return;
		}
		if (interactionState === undefined) {
			pin();
			deferredUnpinRef.current = setTimeout(() => {
				deferredUnpinRef.current = undefined;
				unpin();
			}, TOOLTIP_LEAVE_DELAY);
		}
	}, [
		active,
		cancelDeferredUnpin,
		isCardHovered,
		interactionState,
		pin,
		targetKey,
		unpin,
	]);

	useEffect(() => {
		if (targetKey === undefined) {
			return;
		}

		const handleKeyDown = (event: KeyboardEvent) => {
			if (event.key === "Escape") {
				dismissTooltip();
			}
		};

		document.addEventListener("keydown", handleKeyDown);
		return () => document.removeEventListener("keydown", handleKeyDown);
	}, [dismissTooltip, targetKey]);

	useEffect(() => {
		if (active !== false && targetKey !== undefined && flowRun === undefined) {
			dismissTooltip();
		}
	}, [active, dismissTooltip, flowRun, targetKey]);

	// Position the tooltip next to the cursor and clamped to the viewport so it is never clipped
	useLayoutEffect(() => {
		const chart = chartRef.current;
		if (!ref.current || !chart || x === undefined || y === undefined) return;

		const chartRect = chart.getBoundingClientRect();
		const { width, height } = ref.current.getBoundingClientRect();
		const PADDING = 8;
		const OFFSET = 12;

		const clamp = (value: number, max: number) =>
			Math.max(PADDING, Math.min(value, max));

		setStyle({
			left: clamp(chartRect.left + x + OFFSET, innerWidth - PADDING - width),
			top: clamp(chartRect.top + y + OFFSET, innerHeight - PADDING - height),
			// Recharts hides its wrapper when the cursor leaves the plot area; stay
			// visible so the tooltip can be reached and its links clicked.
			visibility: "visible",
		});
	}, [chartRef, x, y]);

	if (active === false || !target || !flowRun) {
		return null;
	}

	const flow = flowRun.flow;
	const deployment = flowRun.deployment;

	const startTime = flowRun.start_time
		? new Date(flowRun.start_time)
		: flowRun.expected_start_time
			? new Date(flowRun.expected_start_time)
			: null;

	return (
		<Card
			ref={ref}
			className="fixed z-50"
			style={style}
			onMouseEnter={() => {
				onInteractionChange(true);
				setIsCardHovered(true);
				cancelDeferredUnpin();
				pin();
			}}
			onMouseLeave={(event) => {
				setIsCardHovered(false);
				const nextTarget = event.relatedTarget;
				if (
					nextTarget instanceof Node &&
					chartRef.current?.contains(nextTarget)
				) {
					onInteractionChange(true);
					cancelDeferredUnpin();
					unpin();
					return;
				}
				onInteractionChange(undefined);
			}}
		>
			<CardHeader>
				<CardTitle className="flex items-center gap-1">
					{flow?.id && (
						<>
							<Link
								to={"/flows/flow/$id"}
								params={{ id: flow.id }}
								className="text-base font-medium"
							>
								{flow.name}
							</Link>
							<ChevronRight className="size-4" />
						</>
					)}
					<Link
						to={"/runs/flow-run/$id"}
						params={{ id: flowRun.id }}
						className="text-base font-medium"
					>
						{flowRun.name}
					</Link>
				</CardTitle>
				{flowRun.state && (
					<CardDescription>
						<StateBadge type={flowRun.state.type} name={flowRun.state.name} />
					</CardDescription>
				)}
			</CardHeader>
			<CardContent className="flex flex-col gap-1">
				{deployment?.id && (
					<DeploymentIconText
						deployment={deployment}
						className="flex items-center gap-1 text-sm font-medium whitespace-nowrap"
					/>
				)}
				<span className="flex items-center gap-1">
					<Clock className="size-4" />
					<p className="text-sm whitespace-nowrap">
						{formatDistanceStrict(0, getRunDuration(flowRun) * 1000, {
							addSuffix: false,
						})}
					</p>
				</span>
				{startTime && (
					<span className="flex items-center gap-1">
						<Calendar className="size-4" />
						<p className="text-sm">
							{formatWithTimeFormat(
								startTime,
								"yyyy/MM/dd hh:mm a",
								timeFormat,
							)}
						</p>
					</span>
				)}
				<div>
					<TagBadgeGroup tags={flowRun.tags ?? []} maxTagsDisplayed={5} />
				</div>
			</CardContent>
		</Card>
	);
};

FlowRunTooltip.displayName = "FlowRunTooltip";
