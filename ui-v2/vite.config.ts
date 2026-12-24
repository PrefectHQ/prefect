import fs from "node:fs";
import path from "node:path";
import { TanStackRouterVite } from "@tanstack/router-plugin/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const TEST_FILE_PATTERN = /\.(test|spec)\.[cm]?[jt]sx?$/;
const ISOLATION_REQUIRED_PATTERN =
	/\bvi\.(mock|doMock|unmock|resetModules|stubEnv|stubGlobal|hoisted)\s*\(|\bObject\.defineProperty\s*\(|\bserver\.(listen|close)\s*\(|\b(?:mock-json-input|mock-use-debounce)\b|["'](?:@\/|\.\.\/src\/)router["']|\.prototype\.[A-Za-z0-9_$]+\s*=/;
const IGNORED_DIRS = new Set([
	"node_modules",
	"e2e",
	"dist",
	".storybook",
	"playwright-report",
	"test-results",
]);

function findIsolatedTestFiles(rootDir: string): string[] {
	const isolated: string[] = [];

	function walk(currentDir: string) {
		for (const entry of fs.readdirSync(currentDir, { withFileTypes: true })) {
			if (entry.isDirectory()) {
				if (!IGNORED_DIRS.has(entry.name)) {
					walk(path.join(currentDir, entry.name));
				}
				continue;
			}
			if (!entry.isFile() || !TEST_FILE_PATTERN.test(entry.name)) {
				continue;
			}
			const fullPath = path.join(currentDir, entry.name);
			const content = fs.readFileSync(fullPath, "utf8");
			if (ISOLATION_REQUIRED_PATTERN.test(content)) {
				isolated.push(
					path.relative(rootDir, fullPath).split(path.sep).join("/"),
				);
			}
		}
	}

	walk(rootDir);
	return isolated.sort();
}

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
	const base =
		mode === "development" ? "" : "/PREFECT_UI_SERVE_BASE_REPLACE_PLACEHOLDER";
	const isolatedTestFiles = process.env.VITEST
		? findIsolatedTestFiles(__dirname)
		: [];
	const baseExclude = ["e2e/**", "node_modules/**"];

	return {
		base,
		plugins: [
			TanStackRouterVite({
				autoCodeSplitting: !process.env.VITEST,
			}),
			react(),
		],
		test: {
			globals: true,
			environment: "jsdom",
			setupFiles: "./tests/setup.ts",
			pool: "threads",
			maxWorkers: process.env.CI ? undefined : "50%",
			exclude: baseExclude,
			coverage: {
				exclude: ["**/*.stories.tsx", "**/*.test.tsx"],
			},
			env: {
				TZ: "UTC",
			},
			projects: [
				{
					extends: true,
					test: {
						name: "dom-shared",
						isolate: false,
						sequence: {
							groupOrder: 0,
						},
						include: ["**/*.{test,spec}.?(c|m)[jt]s?(x)"],
						exclude: [...baseExclude, ...isolatedTestFiles],
					},
				},
				...(isolatedTestFiles.length > 0
					? [
							{
								extends: true,
								test: {
									name: "dom-isolated",
									isolate: true,
									sequence: {
										groupOrder: 1,
									},
									include: isolatedTestFiles,
								},
							},
						]
					: []),
			],
		},
		resolve: {
			alias: {
				"@": path.resolve(__dirname, "./src"),
				"@tests": path.resolve(__dirname, "./tests"),
			},
		},
		build: {
			sourcemap: false,
			rollupOptions: {
				output: {
					manualChunks(id) {
						// React core - loaded on every page
						if (
							id.includes("node_modules/react-dom/") ||
							id.includes("node_modules/react/")
						) {
							return "vendor-react";
						}
						// TanStack ecosystem - loaded on every page
						if (id.includes("node_modules/@tanstack/")) {
							return "vendor-tanstack";
						}
						// Charts - only needed on dashboard and detail pages
						if (id.includes("node_modules/recharts/")) {
							return "vendor-recharts";
						}
						// Code editor - only needed on blocks/automations edit pages
						if (
							id.includes("node_modules/@codemirror/") ||
							id.includes("node_modules/@uiw/react-codemirror/")
						) {
							return "vendor-codemirror";
						}
						// Radix UI primitives - used throughout
						if (id.includes("node_modules/@radix-ui/")) {
							return "vendor-radix";
						}
						// Date utilities - used on dashboard and scheduling pages
						if (
							id.includes("node_modules/date-fns/") ||
							id.includes("node_modules/date-fns-tz/") ||
							id.includes("node_modules/cron-parser/") ||
							id.includes("node_modules/cronstrue/") ||
							id.includes("node_modules/rrule/")
						) {
							return "vendor-date";
						}
						// Graph visualization - only needed on flow run detail pages
						if (
							id.includes("node_modules/pixi.js/") ||
							id.includes("node_modules/pixi-viewport/") ||
							id.includes("node_modules/@pixi/")
						) {
							return "vendor-pixi";
						}
						// Form handling - used in create/edit pages
						if (
							id.includes("node_modules/react-hook-form/") ||
							id.includes("node_modules/@hookform/") ||
							id.includes("node_modules/zod/")
						) {
							return "vendor-forms";
						}
						// Markdown rendering - used in artifact display
						if (
							id.includes("node_modules/react-markdown/") ||
							id.includes("node_modules/remark-gfm/")
						) {
							return "vendor-markdown";
						}
						// Mermaid diagram rendering - lazily loaded by markdown blocks
						if (
							id.includes("node_modules/mermaid/") ||
							id.includes("node_modules/dagre-d3-es/") ||
							id.includes("node_modules/cytoscape") ||
							id.includes("node_modules/khroma/") ||
							id.includes("node_modules/elkjs/")
						) {
							return "vendor-mermaid";
						}
					},
				},
			},
		},
	};
});
