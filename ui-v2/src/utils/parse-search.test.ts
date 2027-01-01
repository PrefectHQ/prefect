import { defaultStringifySearch } from "@tanstack/react-router";
import { describe, expect, it } from "vitest";
import { parseSearch } from "./parse-search";

describe("parseSearch", () => {
	it.each(["1.0", "2024", "true", "null", "1e3"])(
		"keeps the V1 text %s as written",
		(text) => {
			expect(parseSearch(`?flows.nameLike=${text}`)).toEqual({
				"flows.nameLike": text,
			});
			expect(parseSearch(`?tag=${text}&tag=prod`)).toEqual({
				tag: [text, "prod"],
			});
		},
	);

	it("reads back the search params that the router writes", () => {
		const search = {
			tags: ["1.0", "true"],
			"flow-run-search": "1.0",
			page: 2,
			hideSubflows: true,
		};
		expect(parseSearch(defaultStringifySearch(search))).toEqual(search);
	});
});
