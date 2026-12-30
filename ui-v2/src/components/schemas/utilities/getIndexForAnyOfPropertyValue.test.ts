import type { ReferenceObject, SchemaObject } from "openapi-typescript";
import { describe, expect, test } from "vitest";
import type { PrefectSchemaObject } from "../types/schemas";
import { getIndexForAnyOfPropertyValue } from "./getIndexForAnyOfPropertyValue";

describe("getIndexForAnyOfPropertyValue", () => {
	const schema: SchemaObject = {
		type: "object",
		properties: {},
	};

	test("returns 0 when value is undefined", () => {
		const property = {
			anyOf: [{ type: "string" }, { type: "number" }],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: undefined, property, schema }),
		).toBe(0);
	});

	test("returns index of string definition for string value", () => {
		const property = {
			anyOf: [{ type: "number" }, { type: "string" }],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: "hello", property, schema }),
		).toBe(1);
	});

	test("returns index of number definition for number value", () => {
		const property = {
			anyOf: [{ type: "string" }, { type: "number" }],
		} as unknown as SchemaObject;
		expect(getIndexForAnyOfPropertyValue({ value: 42, property, schema })).toBe(
			1,
		);
	});

	test("returns index of boolean definition for boolean value", () => {
		const property = {
			anyOf: [{ type: "string" }, { type: "boolean" }],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: true, property, schema }),
		).toBe(1);
	});

	test("returns index of enum definition for string value in the enum", () => {
		const property = {
			anyOf: [
				{ type: "string", format: "date" },
				{ type: "string", enum: ["today", "prev", "prev_td"] },
			],
		} as SchemaObject & { anyOf: SchemaObject[] };
		expect(
			getIndexForAnyOfPropertyValue({ value: "prev_td", property, schema }),
		).toBe(1);
	});

	test("returns index of non enum definition for string value not in the enum", () => {
		const property = {
			anyOf: [
				{ type: "string", format: "date" },
				{ type: "string", enum: ["today", "prev", "prev_td"] },
			],
		} as SchemaObject & { anyOf: SchemaObject[] };
		expect(
			getIndexForAnyOfPropertyValue({ value: "2024-01-15", property, schema }),
		).toBe(0);
	});

	test("returns index of matching enum definition when every definition is an enum", () => {
		const property = {
			anyOf: [
				{ type: "string", enum: ["a", "b"] },
				{ type: "string", enum: ["c", "d"] },
			],
		} as SchemaObject & { anyOf: SchemaObject[] };
		expect(
			getIndexForAnyOfPropertyValue({ value: "c", property, schema }),
		).toBe(1);
	});

	test("returns index of referenced enum definition without a type", () => {
		const schemaWithDefinitions = {
			type: "object",
			properties: {},
			definitions: {
				AsyncDriver: { enum: ["postgresql+asyncpg", "sqlite+aiosqlite"] },
				SyncDriver: { enum: ["postgresql+psycopg2", "sqlite+pysqlite"] },
			},
		} as SchemaObject & {
			definitions: Record<string, { enum: string[] }>;
		};
		const property = {
			anyOf: [
				{ $ref: "#/definitions/AsyncDriver" },
				{ $ref: "#/definitions/SyncDriver" },
				{ type: "string" },
			],
		} as SchemaObject & {
			anyOf: (SchemaObject | ReferenceObject)[];
		};
		expect(
			getIndexForAnyOfPropertyValue({
				value: "sqlite+pysqlite",
				property,
				schema: schemaWithDefinitions,
			}),
		).toBe(1);
	});

	test("returns index of enum definition for number value in the enum", () => {
		const property = {
			anyOf: [{ type: "integer" }, { type: "integer", enum: [1, 2, 3] }],
		} as SchemaObject & { anyOf: SchemaObject[] };
		expect(getIndexForAnyOfPropertyValue({ value: 2, property, schema })).toBe(
			1,
		);
	});

	describe("prefect kind values", () => {
		test("returns index of typeless definition for json prefect kind value", () => {
			const property = {
				anyOf: [{ type: "string", format: "password" }, { type: "string" }, {}],
			} as unknown as SchemaObject;
			const value = { __prefect_kind: "json", value: '{"key": "val"}' };
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				2,
			);
		});

		test("returns index of typeless definition for jinja prefect kind value", () => {
			const property = {
				anyOf: [{ type: "string", format: "password" }, { type: "string" }, {}],
			} as unknown as SchemaObject;
			const value = {
				__prefect_kind: "jinja",
				template: "{{ flow_run.name }}",
			};
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				2,
			);
		});

		test("returns index of typeless definition for workspace_variable prefect kind value", () => {
			const property = {
				anyOf: [{ type: "string", format: "password" }, { type: "string" }, {}],
			} as unknown as SchemaObject;
			const value = {
				__prefect_kind: "workspace_variable",
				variable_name: "my_var",
			};
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				2,
			);
		});

		test("falls back to 0 when no typeless definition exists for prefect kind value", () => {
			const property = {
				anyOf: [{ type: "string" }, { type: "number" }],
			} as unknown as SchemaObject;
			const value = { __prefect_kind: "json", value: '{"key": "val"}' };
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				0,
			);
		});
	});

	describe("record values", () => {
		test("returns index of the definition with the most properties in common", () => {
			const property = {
				anyOf: [
					{ type: "object", properties: { a: { type: "string" } } },
					{
						type: "object",
						properties: { a: { type: "string" }, b: { type: "string" } },
					},
				],
			} as unknown as SchemaObject;
			expect(
				getIndexForAnyOfPropertyValue({
					value: { a: "1", b: "2" },
					property,
					schema,
				}),
			).toBe(1);
		});

		test.each([
			{ kind: "names", items: null, exclude: null },
			{ kind: "names", version: 1, names: ["alice"] },
			{ kind: "names", version: 1, items: null, exclude: null },
			{ kind: "names", version: 2, items: null },
			{ kind: { __prefect_kind: "json", value: '"names"' }, names: ["alice"] },
			{ kind: { __prefect_kind: "json", value: '"names"' }, items: null },
			{ kind: { __prefect_kind: "json", value: '"nam' }, names: ["alice"] },
			{
				kind: { __prefect_kind: "workspace_variable", variable_name: "target" },
				names: ["alice"],
			},
			{ version: 1, names: ["alice"] },
		])("selects the names branch for %j", (value) => {
			const property: SchemaObject = {
				type: "object",
				discriminator: { propertyName: "kind" },
				anyOf: [
					{
						type: "object",
						properties: {
							kind: { type: "string", const: "items" },
							version: { type: "integer", const: 1 },
							items: { type: "array" },
							exclude: { type: "array" },
						},
					},
					{
						type: "object",
						properties: {
							kind: { type: "string", const: "names" },
							version: { type: "integer", const: 1 },
							names: { type: "array" },
						},
					},
				],
			};
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				1,
			);
		});

		test.each([
			[{ source: "false", flag: true }, 0],
			[{ source: false }, 1],
		] as const)(
			"preserves the type of a mapped discriminator %j",
			(value, index) => {
				const property: SchemaObject = {
					type: "object",
					discriminator: {
						propertyName: "source",
						mapping: {
							false: "#/definitions/Text",
							False: "#/definitions/Flag",
						},
					},
					anyOf: [
						{ $ref: "#/definitions/Text" },
						{ $ref: "#/definitions/Flag" },
					],
				};
				const root: PrefectSchemaObject = {
					type: "object",
					definitions: {
						Text: {
							type: "object",
							properties: { source: { type: "string" } },
						},
						Flag: {
							type: "object",
							properties: {
								source: { type: "boolean", const: false },
								flag: { type: "boolean" },
							},
						},
					},
				};
				expect(
					getIndexForAnyOfPropertyValue({ value, property, schema: root }),
				).toBe(index);
			},
		);

		test.each([
			{ kind: "names", items: null },
			{ kind: "shared", names: ["alice"] },
		])("uses only unambiguous discriminator enum values for %j", (value) => {
			const property: SchemaObject = {
				type: "object",
				discriminator: { propertyName: "kind" },
				anyOf: [
					{
						type: "object",
						properties: {
							kind: { type: "string", enum: ["items", "shared"] },
							items: { type: "array" },
						},
					},
					{
						type: "object",
						properties: {
							kind: { type: "string", enum: ["names", "shared"] },
							names: { type: "array" },
						},
					},
				],
			};
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				1,
			);
		});

		test("prefers more shared keys when both branches accept the same version", () => {
			const property: SchemaObject = {
				type: "object",
				anyOf: [
					{
						type: "object",
						required: ["version", "items"],
						properties: {
							version: { type: "integer", const: 1 },
							items: { type: "array" },
						},
					},
					{
						type: "object",
						required: ["version", "names"],
						properties: {
							version: { type: "integer" },
							names: { type: "array" },
						},
					},
				],
			};
			const value = { version: 1, names: ["alice"] };
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				1,
			);
		});

		test("uses shared keys for untagged branches with nested JSON inputs", () => {
			const property: SchemaObject = {
				type: "object",
				anyOf: [
					{
						type: "object",
						properties: {
							tag: { type: "object", const: { meta: { kind: "items" } } },
							items: { type: "array" },
						},
					},
					{
						type: "object",
						properties: {
							tag: { type: "object", const: { meta: { kind: "names" } } },
							names: { type: "array" },
						},
					},
				],
			};
			const value = {
				tag: { meta: { __prefect_kind: "json", value: '{"kind":"names"}' } },
				names: ["alice"],
			};
			expect(getIndexForAnyOfPropertyValue({ value, property, schema })).toBe(
				1,
			);
		});

		test("returns index of the object definition when no definition declares properties", () => {
			const property = {
				anyOf: [{ type: "null" }, { type: "object" }],
			} as unknown as SchemaObject;
			expect(
				getIndexForAnyOfPropertyValue({
					value: { retries: 2 },
					property,
					schema,
				}),
			).toBe(1);
		});

		test("returns index of the dict definition over a structured definition with no property keys in common", () => {
			const property = {
				anyOf: [
					{ type: "object", properties: { a: { type: "string" } } },
					{ type: "object" },
				],
			} as unknown as SchemaObject;
			expect(
				getIndexForAnyOfPropertyValue({
					value: { unexpected: "value" },
					property,
					schema,
				}),
			).toBe(1);
		});

		test("returns index of the object definition when no property keys are in common", () => {
			const property = {
				anyOf: [
					{ type: "null" },
					{ type: "object", properties: { a: { type: "string" } } },
				],
			} as unknown as SchemaObject;
			expect(
				getIndexForAnyOfPropertyValue({
					value: { unexpected: "value" },
					property,
					schema,
				}),
			).toBe(1);
		});
	});

	test("returns 0 when no definition matches the value", () => {
		const property = {
			anyOf: [{ type: "string" }, { type: "null" }],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({
				value: { unexpected: "value" },
				property,
				schema,
			}),
		).toBe(0);
	});

	test("returns index of the definition whose const matches the value", () => {
		const property = {
			anyOf: [
				{ type: "string" },
				{ type: "string", const: "bar" },
				{ type: "null" },
			],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: "bar", property, schema }),
		).toBe(1);
	});

	test("returns index of the string definition when no const matches the value", () => {
		const property = {
			anyOf: [
				{ type: "null" },
				{ type: "string" },
				{ type: "string", const: "bar" },
			],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: "foo", property, schema }),
		).toBe(1);
	});

	test("returns index of the string definition that follows a const definition", () => {
		const property = {
			anyOf: [{ type: "string", const: "bar" }, { type: "string" }],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: "foo", property, schema }),
		).toBe(1);
	});

	test("returns index of the definition whose const is structurally equal to the value", () => {
		const property = {
			anyOf: [
				{ type: "object" },
				{ type: "object", const: { mode: "fast" } },
				{ type: "array", const: ["a", "b"] },
			],
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({
				value: { mode: "fast" },
				property,
				schema,
			}),
		).toBe(1);
		expect(
			getIndexForAnyOfPropertyValue({ value: ["a", "b"], property, schema }),
		).toBe(2);
	});

	test("returns index of the referenced definition whose const sibling matches the value", () => {
		const schemaWithDefinitions = {
			type: "object",
			properties: {},
			definitions: {
				Mode: { type: "string" },
			},
		} as unknown as SchemaObject;
		const property = {
			anyOf: [{ type: "string" }, { $ref: "#/definitions/Mode", const: "bar" }],
		} as SchemaObject & { anyOf: (SchemaObject | ReferenceObject)[] };
		expect(
			getIndexForAnyOfPropertyValue({
				value: "bar",
				property,
				schema: schemaWithDefinitions,
			}),
		).toBe(1);
	});

	test("returns 0 when using default value and value is undefined", () => {
		const property = {
			anyOf: [{ type: "string" }, { type: "number" }],
			default: "default-value",
		} as unknown as SchemaObject;
		expect(
			getIndexForAnyOfPropertyValue({ value: undefined, property, schema }),
		).toBe(0);
	});
});
