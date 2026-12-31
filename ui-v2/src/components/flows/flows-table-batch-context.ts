import { createContext } from "react";
import { buildFilterFlowRunsQuery } from "@/api/flow-runs";
import type { SimpleNextFlowRun } from "@/api/flows";

export const NUMBER_OF_ACTIVITY_BARS = 16;

export const buildFlowRecentRunsQuery = (flowId: string) =>
	buildFilterFlowRunsQuery({
		flows: { operator: "and_", id: { any_: [flowId] } },
		flow_runs: {
			operator: "and_",
			start_time: { is_null_: false },
		},
		offset: 0,
		limit: NUMBER_OF_ACTIVITY_BARS,
		sort: "START_TIME_DESC",
	});

export type FlowsTableBatchData = {
	nextRunsMap: Record<string, SimpleNextFlowRun | null> | undefined;
	deploymentsCount: {
		data: Record<string, number> | undefined;
		isSuccess: boolean;
		isPlaceholderData: boolean;
	};
};

export const FlowsTableBatchDataContext =
	createContext<FlowsTableBatchData | null>(null);
