import { QueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { buildApiUrl, createWrapper, server } from "@tests/utils";
import { HttpResponse, http } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";

import { csrfTokenManager } from "@/api/csrf";
import { createFakeAutomation } from "@/mocks";

import {
	type Automation,
	buildGetAutomationQuery,
	buildListAllAutomationsQuery,
	buildListAutomationsQuery,
	buildListAutomationsRelatedQuery,
	queryKeyFactory,
	useCreateAutomation,
	useDeleteAutomation,
	useUpdateAutomation,
	useValidateTemplate,
} from "./automations";

describe("automations queries and mutations", () => {
	const seedAutomationsData = () => [
		createFakeAutomation({ id: "0" }),
		createFakeAutomation({ id: "1" }),
	];

	const mockFetchListAutomationsAPI = (automations: Array<Automation>) => {
		server.use(
			http.post(buildApiUrl("/automations/filter"), () => {
				return HttpResponse.json(automations);
			}),
		);
	};

	const mockFetchGetAutomationsAPI = (automation: Automation) => {
		server.use(
			http.get(buildApiUrl("/automations/:id"), () => {
				return HttpResponse.json(automation);
			}),
		);
	};

	const mockFetchListRelatedAutomationsAPI = (
		automations: Array<Automation>,
	) => {
		server.use(
			http.get(buildApiUrl("/automations/related-to/:resource_id"), () => {
				return HttpResponse.json(automations);
			}),
		);
	};

	const filter = { sort: "CREATED_DESC", offset: 0 } as const;

	it("does not return partial results when a later page fails", async () => {
		server.use(
			http.post(buildApiUrl("/automations/filter"), async ({ request }) => {
				const { offset } = (await request.json()) as { offset: number };
				return offset === 0
					? HttpResponse.json(seedAutomationsData())
					: HttpResponse.json(
							{ detail: "Later page unavailable" },
							{ status: 500 },
						);
			}),
		);
		const queryClient = new QueryClient();
		await expect(
			queryClient.fetchQuery({
				...buildListAllAutomationsQuery(),
				retry: false,
			}),
		).rejects.toThrow("Later page unavailable");
	});

	it("is stores automation list data", async () => {
		// ------------ Mock API requests when cache is empty
		const mockList = seedAutomationsData();
		mockFetchListAutomationsAPI(mockList);

		// ------------ Initialize hooks to test
		const { result } = renderHook(
			() => useSuspenseQuery(buildListAutomationsQuery(filter)),
			{ wrapper: createWrapper() },
		);

		// ------------ Assert
		await waitFor(() => expect(result.current.isSuccess).toBe(true));
		expect(result.current.data).toEqual(mockList);
	});

	it("is stores automation list data based on resource id relation", async () => {
		// ------------ Mock API requests when cache is empty
		const mockList = seedAutomationsData();
		mockFetchListRelatedAutomationsAPI(mockList);

		// ------------ Initialize hooks to test
		const { result } = renderHook(
			() =>
				useSuspenseQuery(
					buildListAutomationsRelatedQuery("prefect.deployment.1234"),
				),
			{ wrapper: createWrapper() },
		);

		// ------------ Assert
		await waitFor(() => expect(result.current.isSuccess).toBe(true));
		expect(result.current.data).toEqual(mockList);
	});

	it("is retrieves single automation data", async () => {
		// ------------ Mock API requests when cache is empty
		const MOCK_ID = "0";
		const mockData = createFakeAutomation({ id: MOCK_ID });
		mockFetchGetAutomationsAPI(mockData);

		// ------------ Initialize hooks to test
		const { result } = renderHook(
			() => useSuspenseQuery(buildGetAutomationQuery(MOCK_ID)),
			{ wrapper: createWrapper() },
		);

		// ------------ Assert
		await waitFor(() => expect(result.current.isSuccess).toBe(true));
		expect(result.current.data).toEqual(mockData);
	});

	it("useDeleteAutomation is able to call delete API and fetches updated cache", async () => {
		const ID_TO_DELETE = "0";
		const queryClient = new QueryClient();

		// ------------ Mock API requests after queries are invalidated
		const mockData = seedAutomationsData().filter(
			(automation) => automation.id !== ID_TO_DELETE,
		);
		mockFetchListAutomationsAPI(mockData);

		// ------------ Initialize cache
		queryClient.setQueryData(
			queryKeyFactory.filter(filter),
			seedAutomationsData(),
		);

		// ------------ Initialize hooks to test
		const { result: useDeleteAutomationResult } = renderHook(
			useDeleteAutomation,
			{ wrapper: createWrapper({ queryClient }) },
		);

		const { result: useListAutomationsResult } = renderHook(
			() => useSuspenseQuery(buildListAutomationsQuery()),
			{ wrapper: createWrapper({ queryClient }) },
		);

		// ------------ Invoke mutation
		act(() => useDeleteAutomationResult.current.deleteAutomation(ID_TO_DELETE));

		// ------------ Assert
		await waitFor(() =>
			expect(useDeleteAutomationResult.current.isSuccess).toBe(true),
		);
		expect(useListAutomationsResult.current.data).toHaveLength(1);
	});

	it("useCreateAutomation() invalidates cache and fetches updated value", async () => {
		const queryClient = new QueryClient();
		const MOCK_NEW_DATA_ID = "2";
		const NEW_AUTOMATION_DATA = createFakeAutomation({
			id: MOCK_NEW_DATA_ID,
			created: "2021-01-01T00:00:00Z",
			updated: "2021-01-01T00:00:00Z",
		});

		const {
			/* eslint-disable @typescript-eslint/no-unused-vars */
			id: _id,
			created: _created,
			updated: _updated,
			/* eslint-enable @typescript-eslint/no-unused-vars */
			...CREATE_AUTOMATION_PAYLOAD
		} = NEW_AUTOMATION_DATA;

		// ------------ Mock API requests after queries are invalidated
		const mockData = [...seedAutomationsData(), NEW_AUTOMATION_DATA];
		mockFetchListAutomationsAPI(mockData);

		// ------------ Initialize cache
		queryClient.setQueryData(
			queryKeyFactory.filter(filter),
			seedAutomationsData(),
		);

		// ------------ Initialize hooks to test
		const { result: useCreateAutomationResult } = renderHook(
			useCreateAutomation,
			{ wrapper: createWrapper({ queryClient }) },
		);

		const { result: useListAutomationsResult } = renderHook(
			() => useSuspenseQuery(buildListAutomationsQuery(filter)),
			{ wrapper: createWrapper({ queryClient }) },
		);

		// ------------ Invoke mutation
		act(() =>
			useCreateAutomationResult.current.createAutomation(
				CREATE_AUTOMATION_PAYLOAD,
			),
		);

		// ------------ Assert
		await waitFor(() =>
			expect(useCreateAutomationResult.current.isSuccess).toBe(true),
		);

		expect(useListAutomationsResult.current.data).toHaveLength(3);

		const newAutomation = useListAutomationsResult.current.data?.find(
			(automation) => automation.id === MOCK_NEW_DATA_ID,
		);
		expect(newAutomation).toMatchObject(NEW_AUTOMATION_DATA);
	});

	it("useUpdateAutomation() invalidates cache and fetches updated value", async () => {
		const queryClient = new QueryClient();
		const MOCK_INITIAL_DATA = seedAutomationsData();
		const MOCK_EDIT_ID = "1";
		const EDITED_AUTOMATION = MOCK_INITIAL_DATA.find(
			(automation) => automation.id === MOCK_EDIT_ID,
		);
		if (!EDITED_AUTOMATION) {
			throw new Error("Expected 'EDITED_AUTOMATION'");
		}
		EDITED_AUTOMATION.name = "Edited automation name";

		const MOCK_EDITED_DATA = MOCK_INITIAL_DATA.map((automation) =>
			automation.id === MOCK_EDIT_ID ? EDITED_AUTOMATION : automation,
		);

		// ------------ Mock API requests after queries are invalidated
		mockFetchListAutomationsAPI(MOCK_EDITED_DATA);

		// ------------ Initialize cache
		queryClient.setQueryData(
			queryKeyFactory.filter(filter),
			seedAutomationsData(),
		);

		// ------------ Initialize hooks to test
		const { result: useUpdateAutomationResult } = renderHook(
			useUpdateAutomation,
			{ wrapper: createWrapper({ queryClient }) },
		);

		const { result: useListAutomationsResult } = renderHook(
			() => useSuspenseQuery(buildListAutomationsQuery(filter)),
			{ wrapper: createWrapper({ queryClient }) },
		);

		// ------------ Invoke mutation
		const { id, enabled } = EDITED_AUTOMATION;
		act(() =>
			useUpdateAutomationResult.current.updateAutomation({
				id,
				enabled,
			}),
		);

		// ------------ Assert
		await waitFor(() =>
			expect(useUpdateAutomationResult.current.isSuccess).toBe(true),
		);

		const editedAutomation = useListAutomationsResult.current.data?.find(
			(automation) => automation.id === MOCK_EDIT_ID,
		);
		expect(editedAutomation).toMatchObject(EDITED_AUTOMATION);
	});

	describe("useValidateTemplate", () => {
		const mockValidateTemplateAPI = (
			isValid: boolean,
			errorDetails?: { line: number; message: string; source: string },
		) => {
			server.use(
				http.post(buildApiUrl("/automations/templates/validate"), () => {
					if (isValid) {
						return new HttpResponse(null, { status: 204 });
					}
					return HttpResponse.json(
						{
							error: errorDetails ?? {
								line: 1,
								message: "Invalid template",
								source: "test",
							},
						},
						{ status: 422 },
					);
				}),
			);
		};

		it("returns valid: true when template is valid", async () => {
			mockValidateTemplateAPI(true);

			const { result } = renderHook(useValidateTemplate, {
				wrapper: createWrapper(),
			});

			let validationResult:
				| { valid: true }
				| { valid: false; error: string }
				| undefined;
			await act(async () => {
				validationResult = await result.current.validateTemplate(
					"Hello {{ flow.name }}",
				);
			});

			expect(validationResult).toEqual({ valid: true });
		});

		it("returns valid: false with error message when template is invalid", async () => {
			mockValidateTemplateAPI(false, {
				line: 1,
				message: "unexpected '}'",
				source: "{{ invalid }",
			});

			const { result } = renderHook(useValidateTemplate, {
				wrapper: createWrapper(),
			});

			let validationResult:
				| { valid: true }
				| { valid: false; error: string }
				| undefined;
			await act(async () => {
				validationResult =
					await result.current.validateTemplate("{{ invalid }");
			});

			expect(validationResult).toEqual({
				valid: false,
				error: "Error on line 1: unexpected '}'",
			});
		});

		describe("with auth and CSRF enabled", () => {
			afterEach(() => {
				vi.restoreAllMocks();
				csrfTokenManager.reset();
			});

			it("sends Authorization and CSRF headers", async () => {
				vi.spyOn(localStorage, "getItem").mockImplementation((key) =>
					key === "prefect-password" ? "YWRtaW46cGFzcw==" : null,
				);
				let receivedHeaders: Headers | undefined;
				server.use(
					http.get("http://localhost:4200/ui-settings", () => {
						return HttpResponse.json({
							api_url: "http://localhost:4200/api",
							csrf_enabled: true,
							auth: "BASIC",
							flags: [],
							scheduler_lookahead: {
								min_runs: 3,
								min_scheduled_time_seconds: 3600,
								max_runs: 100,
								max_scheduled_time_seconds: 8640000,
							},
						});
					}),
					http.post(
						buildApiUrl("/automations/templates/validate"),
						({ request }) => {
							receivedHeaders = request.headers;
							if (
								request.headers.get("Authorization") !==
								"Basic YWRtaW46cGFzcw=="
							) {
								return new HttpResponse(null, { status: 401 });
							}
							return new HttpResponse(null, { status: 204 });
						},
					),
				);

				const { result } = renderHook(useValidateTemplate, {
					wrapper: createWrapper(),
				});

				let validationResult:
					| { valid: true }
					| { valid: false; error: string }
					| undefined;
				await act(async () => {
					validationResult = await result.current.validateTemplate(
						"Hello {{ flow.name }}",
					);
				});

				expect(validationResult).toEqual({ valid: true });
				expect(receivedHeaders?.get("Authorization")).toBe(
					"Basic YWRtaW46cGFzcw==",
				);
				expect(receivedHeaders?.get("Prefect-Csrf-Token")).toBe(
					"test-csrf-token",
				);
				expect(receivedHeaders?.get("Prefect-Csrf-Client")).toBeTruthy();
			});
		});

		it("returns generic error message when error details are missing", async () => {
			server.use(
				http.post(buildApiUrl("/automations/templates/validate"), () => {
					return HttpResponse.json({}, { status: 422 });
				}),
			);

			const { result } = renderHook(useValidateTemplate, {
				wrapper: createWrapper(),
			});

			let validationResult:
				| { valid: true }
				| { valid: false; error: string }
				| undefined;
			await act(async () => {
				validationResult =
					await result.current.validateTemplate("{{ invalid }");
			});

			expect(validationResult).toEqual({
				valid: false,
				error: "Template validation failed",
			});
		});
	});
});
