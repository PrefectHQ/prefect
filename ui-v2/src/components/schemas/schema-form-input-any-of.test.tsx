import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { SchemaObject } from "openapi-typescript";
import { startTransition, useEffect, useState } from "react";
import { describe, expect, test, vi } from "vitest";
import "@/mocks/mock-json-input";
import { SchemaForm } from "./schema-form";
import { SchemaFormInputAnyOf } from "./schema-form-input-any-of";
import { SchemaFormProvider } from "./schema-form-provider";
import type { PrefectSchemaObject } from "./types/schemas";
import type { SchemaFormValues } from "./types/values";

const SECRET_LIKE_SCHEMA = {
	type: "object",
	properties: {
		value: {
			anyOf: [{ type: "string", format: "password" }, { type: "string" }, {}],
		},
	},
} as unknown as PrefectSchemaObject;

const SECRET_LIKE_PROPERTY = {
	anyOf: [{ type: "string", format: "password" }, { type: "string" }, {}],
} as unknown as SchemaObject & { anyOf: SchemaObject[] };

function renderWithSchemaContext(
	ui: React.ReactElement,
	schema = SECRET_LIKE_SCHEMA,
) {
	return render(
		<SchemaFormProvider schema={schema} kinds={[]}>
			{ui}
		</SchemaFormProvider>,
	);
}

function getCriteriaSchema(
	discriminator: SchemaObject["discriminator"],
): PrefectSchemaObject {
	const optionalList: SchemaObject = {
		type: "array",
		anyOf: [{ type: "array", items: { type: "string" } }, { type: "null" }],
		default: null,
	};
	const target: SchemaObject = {
		type: "object",
		title: "Field",
		discriminator,
		oneOf: [
			{ $ref: "#/definitions/ByItems" },
			{ $ref: "#/definitions/ByNames" },
			{ $ref: "#/definitions/ByScope" },
		],
	};
	return {
		type: "object",
		properties: {
			criteria: {
				type: "object",
				anyOf: [{ $ref: "#/definitions/Criteria" }, { type: "null" }],
				default: null,
			},
		},
		definitions: {
			Criteria: {
				type: "object",
				title: "Criteria",
				properties: {
					target: {
						type: "object",
						anyOf: [target, { type: "null" }],
						default: null,
					},
				},
			},
			ByItems: {
				type: "object",
				title: "ByItems",
				properties: {
					kind: { type: "string", const: "items", default: "items" },
					items: optionalList,
					exclude: optionalList,
				},
			},
			ByNames: {
				type: "object",
				title: "ByNames",
				properties: {
					kind: { type: "string", const: "names", default: "names" },
					names: optionalList,
					exclude: optionalList,
				},
			},
			ByScope: {
				type: "object",
				title: "ByScope",
				properties: {
					kind: { type: "string", const: "scope", default: "scope" },
					scope: { type: "string", enum: ["internal", "external"] },
				},
				required: ["scope"],
			},
		},
	};
}

describe("SchemaFormInputAnyOf", () => {
	test.each([
		{
			label: "discriminated",
			discriminator: {
				propertyName: "kind",
				mapping: {
					items: "#/definitions/ByItems",
					names: "#/definitions/ByNames",
					scope: "#/definitions/ByScope",
				},
			},
		},
		{ label: "untagged", discriminator: undefined },
	])(
		"switches nested $label oneOf tabs without carrying over fields",
		async ({ discriminator }) => {
			const user = userEvent.setup();
			const onChange = vi.fn();
			const schema = getCriteriaSchema(discriminator);

			function Wrapper() {
				const [values, setValues] = useState<SchemaFormValues>({});
				return (
					<SchemaForm
						schema={schema}
						values={values}
						onValuesChange={(next) => {
							// Let the tab switch render before the parent returns the new values.
							startTransition(() => setValues(next));
							onChange(next);
						}}
						errors={[]}
						kinds={["json"]}
					/>
				);
			}

			render(<Wrapper />);
			await user.click(screen.getByRole("tab", { name: "Criteria" }));
			await user.click(screen.getByRole("tab", { name: "Field" }));
			for (const [name, expected] of [
				["ByItems", { kind: "items", items: null, exclude: null }],
				["ByNames", { kind: "names", names: null, exclude: null }],
				["ByScope", { kind: "scope" }],
				["ByItems", { kind: "items", items: null, exclude: null }],
			] as const) {
				await user.click(screen.getByRole("tab", { name }));
				expect(screen.getByRole("tab", { name, selected: true })).toBeVisible();
				expect(onChange).toHaveBeenLastCalledWith({
					criteria: { target: expected },
				});
			}
		},
	);

	test("renders tabs for anyOf definitions", () => {
		const onValueChange = vi.fn();

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={undefined}
				property={SECRET_LIKE_PROPERTY}
				onValueChange={onValueChange}
				errors={[]}
			/>,
		);

		expect(screen.getByRole("tab", { name: "password" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "str" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "Field" })).toBeInTheDocument();
	});

	test("tabs remain visible when value is a json prefect kind", () => {
		const onValueChange = vi.fn();
		const jsonValue = { __prefect_kind: "json", value: '{"key": "val"}' };

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={jsonValue}
				property={SECRET_LIKE_PROPERTY}
				onValueChange={onValueChange}
				errors={[]}
			/>,
		);

		expect(screen.getByRole("tab", { name: "password" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "str" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "Field" })).toBeInTheDocument();
	});

	test("tabs remain visible when value is a jinja prefect kind", () => {
		const onValueChange = vi.fn();
		const jinjaValue = {
			__prefect_kind: "jinja",
			template: "{{ flow_run.name }}",
		};

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={jinjaValue}
				property={SECRET_LIKE_PROPERTY}
				onValueChange={onValueChange}
				errors={[]}
			/>,
		);

		expect(screen.getByRole("tab", { name: "password" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "str" })).toBeInTheDocument();
		expect(screen.getByRole("tab", { name: "Field" })).toBeInTheDocument();
	});

	test("selects the correct tab for a json prefect kind value", () => {
		const onValueChange = vi.fn();
		const jsonValue = { __prefect_kind: "json", value: '{"key": "val"}' };

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={jsonValue}
				property={SECRET_LIKE_PROPERTY}
				onValueChange={onValueChange}
				errors={[]}
			/>,
		);

		const fieldTab = screen.getByRole("tab", { name: "Field" });
		expect(fieldTab).toHaveAttribute("aria-selected", "true");
	});

	test("can switch from Field tab back to password tab", async () => {
		const user = userEvent.setup();

		function Wrapper() {
			const [value, setValue] = useState<unknown>({
				__prefect_kind: "json",
				value: '{"key": "val"}',
			});

			return (
				<SchemaFormProvider schema={SECRET_LIKE_SCHEMA} kinds={[]}>
					<SchemaFormInputAnyOf
						value={value}
						property={SECRET_LIKE_PROPERTY}
						onValueChange={setValue}
						errors={[]}
					/>
				</SchemaFormProvider>
			);
		}

		render(<Wrapper />);

		const fieldTab = screen.getByRole("tab", { name: "Field" });
		expect(fieldTab).toHaveAttribute("aria-selected", "true");

		const passwordTab = screen.getByRole("tab", { name: "password" });
		await user.click(passwordTab);

		expect(passwordTab).toHaveAttribute("aria-selected", "true");
		expect(fieldTab).toHaveAttribute("aria-selected", "false");
	});

	test("can switch from password tab to Field tab and back", async () => {
		const user = userEvent.setup();

		function Wrapper() {
			const [value, setValue] = useState<unknown>(undefined);

			return (
				<SchemaFormProvider schema={SECRET_LIKE_SCHEMA} kinds={[]}>
					<SchemaFormInputAnyOf
						value={value}
						property={SECRET_LIKE_PROPERTY}
						onValueChange={setValue}
						errors={[]}
					/>
				</SchemaFormProvider>
			);
		}

		render(<Wrapper />);

		const passwordTab = screen.getByRole("tab", { name: "password" });
		const fieldTab = screen.getByRole("tab", { name: "Field" });

		expect(passwordTab).toHaveAttribute("aria-selected", "true");

		await user.click(fieldTab);
		expect(fieldTab).toHaveAttribute("aria-selected", "true");
		expect(screen.getByRole("tab", { name: "password" })).toBeInTheDocument();

		await user.click(screen.getByRole("tab", { name: "password" }));
		expect(screen.getByRole("tab", { name: "password" })).toHaveAttribute(
			"aria-selected",
			"true",
		);
	});

	test("reports null when switching to the None branch", async () => {
		const user = userEvent.setup();
		const onValueChange = vi.fn();

		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [{ type: "string" }, { type: "null" }],
			default: "value.split(',')",
		} as SchemaObject & { anyOf: SchemaObject[] };

		function Wrapper() {
			const [value, setValue] = useState<unknown>("value.split(',')");

			onValueChange.mockImplementation((newValue: unknown) =>
				setValue(newValue),
			);

			return (
				<SchemaFormProvider schema={schema} kinds={[]}>
					<SchemaFormInputAnyOf
						value={value}
						property={property}
						onValueChange={onValueChange}
						errors={[]}
					/>
				</SchemaFormProvider>
			);
		}

		render(<Wrapper />);

		await user.click(screen.getByRole("tab", { name: "None" }));

		await waitFor(() => {
			expect(onValueChange).toHaveBeenLastCalledWith(null);
		});

		expect(screen.getByRole("tab", { name: "None" })).toHaveAttribute(
			"aria-selected",
			"true",
		);
	});

	test("keeps the None branch selected for an existing null value", async () => {
		const onValueChange = vi.fn();

		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [{ type: "string" }, { type: "null" }],
			default: "value.split(',')",
		} as SchemaObject & { anyOf: SchemaObject[] };

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={null}
				property={property}
				onValueChange={onValueChange}
				errors={[]}
			/>,
			schema,
		);

		expect(screen.getByRole("tab", { name: "None" })).toHaveAttribute(
			"aria-selected",
			"true",
		);

		await waitFor(() => {
			expect(onValueChange).not.toHaveBeenCalled();
		});
	});

	test("selects the object branch for a record value when no branch declares properties", () => {
		const onValueChange = vi.fn();

		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [{ type: "null" }, { type: "object", title: "dict" }],
			default: null,
		} as SchemaObject & { anyOf: SchemaObject[] };

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={{ retries: 2 }}
				property={property}
				onValueChange={onValueChange}
				errors={[]}
			/>,
			schema,
		);

		expect(screen.getByRole("tab", { name: "dict" })).toHaveAttribute(
			"aria-selected",
			"true",
		);
	});

	test("selects the first branch when the value matches no branch", () => {
		const onValueChange = vi.fn();

		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [{ type: "string", title: "str" }, { type: "null" }],
		} as SchemaObject & { anyOf: SchemaObject[] };

		renderWithSchemaContext(
			<SchemaFormInputAnyOf
				value={{ unexpected: "value" }}
				property={property}
				onValueChange={onValueChange}
				errors={[]}
			/>,
			schema,
		);

		expect(screen.getByRole("tab", { name: "str" })).toHaveAttribute(
			"aria-selected",
			"true",
		);
	});

	test("emits the const value when the user selects a literal branch", async () => {
		const user = userEvent.setup();
		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [
				{ type: "array", items: { type: "string" } },
				{ type: "string", const: "bar" },
				{ type: "null" },
			],
		} as SchemaObject & { anyOf: SchemaObject[] };
		const onValueChange = vi.fn();

		render(
			<SchemaFormProvider schema={schema} kinds={[]}>
				<SchemaFormInputAnyOf
					value={null}
					property={property}
					onValueChange={onValueChange}
					errors={[]}
				/>
			</SchemaFormProvider>,
		);

		await user.click(screen.getByRole("tab", { name: "str" }));

		await waitFor(() => {
			expect(onValueChange).toHaveBeenLastCalledWith("bar");
		});
	});

	test("emits the const value when the user returns to an edited literal branch", async () => {
		const user = userEvent.setup();
		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [{ type: "string", const: "bar" }, { type: "null" }],
		} as SchemaObject & { anyOf: SchemaObject[] };
		const onValueChange = vi.fn();

		function ControlledAnyOf() {
			const [value, setValue] = useState<unknown>("bar");

			return (
				<SchemaFormInputAnyOf
					value={value}
					property={property}
					onValueChange={(newValue) => {
						onValueChange(newValue);
						setValue(newValue);
					}}
					errors={[]}
				/>
			);
		}

		render(
			<SchemaFormProvider schema={schema} kinds={[]}>
				<ControlledAnyOf />
			</SchemaFormProvider>,
		);

		await user.type(screen.getByRole("textbox"), "baz");
		await user.click(screen.getByRole("tab", { name: "None" }));
		await user.click(screen.getByRole("tab", { name: "str" }));

		await waitFor(() => {
			expect(onValueChange).toHaveBeenLastCalledWith("bar");
		});
	});

	test("selects the matching branch when a controlled value arrives after mount", async () => {
		const schema: PrefectSchemaObject = {
			type: "object",
			properties: {},
		};
		const property = {
			anyOf: [
				{ type: "string", format: "date", title: "Date" },
				{
					type: "string",
					title: "Relative date",
					enum: ["today", "prev_td"],
				},
			],
		} as SchemaObject & { anyOf: SchemaObject[] };

		function Wrapper() {
			const [value, setValue] = useState<unknown>(undefined);

			useEffect(() => {
				setValue("prev_td");
			}, []);

			return (
				<SchemaFormProvider schema={schema} kinds={[]}>
					<SchemaFormInputAnyOf
						value={value}
						property={property}
						onValueChange={setValue}
						errors={[]}
					/>
				</SchemaFormProvider>
			);
		}

		render(<Wrapper />);

		await waitFor(() => {
			expect(
				screen.getByRole("tab", { name: "Relative date" }),
			).toHaveAttribute("aria-selected", "true");
		});
	});
});
