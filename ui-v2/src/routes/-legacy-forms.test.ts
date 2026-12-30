import { defaultParseSearch } from "@tanstack/react-router";
import { expect, it } from "vitest";
import { Route as Automation } from "./automations/create";
import { Route as Run } from "./deployments/deployment_.$id.run";

it("accepts encoded V1 and native V2 custom run parameters", () => {
	const schema = Run.options.validateSearch;
	if (!schema || !("parse" in schema))
		throw new Error("Expected a search schema");
	const parameters = { name: "50% café", count: 2 };
	const query = new URLSearchParams({
		parameters: encodeURIComponent(JSON.stringify(parameters)),
	});
	expect(schema.parse(defaultParseSearch(query.toString()))).toEqual({
		parameters,
	});
	expect(schema.parse({ parameters })).toEqual({ parameters });
});

it("accepts repeated encoded actions and a native action", () => {
	const schema = Automation.options.validateSearch;
	if (!schema || !("parse" in schema))
		throw new Error("Expected a search schema");
	const actions = [
		{ type: "pause-work-pool" },
		{ type: "run-deployment", deploymentId: "abc", parameters: {} },
	];
	const query = new URLSearchParams();
	for (const action of actions)
		query.append("actions", encodeURIComponent(JSON.stringify(action)));
	expect(schema.parse(defaultParseSearch(query.toString()))).toMatchObject({
		actions: [
			actions[0],
			{ type: "run-deployment", deployment_id: "abc", parameters: {} },
		],
	});
	expect(schema.parse({ actions: actions[0] })).toMatchObject({
		actions: actions[0],
	});
});
