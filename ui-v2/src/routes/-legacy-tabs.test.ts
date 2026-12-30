import { describe, expect, it } from "vitest";
import { Route as Limit } from "./concurrency-limits/concurrency-limit.$id";
import { Route as Limits } from "./concurrency-limits/index";
import { Route as Events } from "./events/index";
import { Route as Flow } from "./flows/flow.$id";
import { Route as FlowRun } from "./runs/flow-run.$id";
import { Route as TaskRun } from "./runs/task-run.$id";

import { Route as Queue } from "./work-pools/work-pool_.$workPoolName.queue.$workQueueName";

it("uses the legacy queue tab unless queueTab is present", () => {
	const schema = Queue.options.validateSearch;
	if (!schema || !("parse" in schema))
		throw new Error("Expected a search schema");
	expect(schema.parse({ tab: "Runs" })).toEqual({ queueTab: "Runs" });
	expect(schema.parse({ tab: "Runs", queueTab: "Details" })).toEqual({
		queueTab: "Details",
	});
});

it("accepts scalar notification filters and array event links", () => {
	const schema = Events.options.validateSearch;
	if (!schema || !("parse" in schema))
		throw new Error("Expected a search schema");
	const id = "prefect.flow-run.abc";
	expect(schema.parse({ resource: id })).toMatchObject({ resource: [id] });
	expect(schema.parse({ resource: [id, "other"] })).toMatchObject({
		resource: [id, "other"],
	});
});

describe("legacy bookmark tabs", () => {
	it.each([
		[Limits, "Global", "global"],
		[Limits, "Task Run", "task-run"],
		[Limit, "Details", "details"],
		[Limit, "Active Task Runs", "active-task-runs"],
		[Flow, "Deployments", "deployments"],
		[FlowRun, "Task Runs", "TaskRuns"],
		[FlowRun, "Subflow Runs", "SubflowRuns"],
		[FlowRun, "Job Variables", "JobVariables"],
		[TaskRun, "Task Inputs", "TaskInputs"],
	] as const)(
		"accepts legacy and current tab values (case %#)",
		(route, legacy, tab) => {
			const schema = route.options.validateSearch;
			if (!schema || !("parse" in schema))
				throw new Error("Expected a search schema");
			expect(schema.parse({ tab: legacy })).toMatchObject({ tab });
			expect(schema.parse({ tab })).toMatchObject({ tab });
		},
	);
});
