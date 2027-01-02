/// <reference lib="dom" />
import * as matchers from "@testing-library/jest-dom/matchers";
import { cleanup } from "@testing-library/react/pure";
import { HttpNetworkFrame } from "msw/experimental";
import { toast } from "sonner";
import { afterAll, afterEach, beforeAll, expect, vi } from "vitest";
import "@testing-library/jest-dom";
import { uiSettings } from "../src/api/ui-settings";
import { server } from "./utils";

// Capture pristine DOM properties once per worker so helpers like mockPointerEvents()
// can be cleanly restored between files when isolate: false is enabled.
const ORIGINAL_DOM_STATE_KEY = Symbol.for("prefect.vitest.originalDomState");
const RESTORABLE_ELEMENT_METHODS = [
	"scrollIntoView",
	"releasePointerCapture",
	"hasPointerCapture",
] as const;
type OriginalDomState = {
	pointerEvent: typeof window.PointerEvent;
	isReactActEnvironment: unknown;
	elementMethods: Record<
		(typeof RESTORABLE_ELEMENT_METHODS)[number],
		PropertyDescriptor | undefined
	>;
};
const globalRecord = globalThis as Record<PropertyKey, unknown>;
if (!globalRecord[ORIGINAL_DOM_STATE_KEY]) {
	globalRecord[ORIGINAL_DOM_STATE_KEY] = {
		pointerEvent: window.PointerEvent,
		isReactActEnvironment: globalRecord.IS_REACT_ACT_ENVIRONMENT,
		elementMethods: {
			scrollIntoView: Object.getOwnPropertyDescriptor(
				window.HTMLElement.prototype,
				"scrollIntoView",
			),
			releasePointerCapture: Object.getOwnPropertyDescriptor(
				window.HTMLElement.prototype,
				"releasePointerCapture",
			),
			hasPointerCapture: Object.getOwnPropertyDescriptor(
				window.HTMLElement.prototype,
				"hasPointerCapture",
			),
		},
	} satisfies OriginalDomState;
}
const originalDomState = globalRecord[
	ORIGINAL_DOM_STATE_KEY
] as OriginalDomState;

function restoreDomGlobals() {
	window.PointerEvent = originalDomState.pointerEvent;
	for (const method of RESTORABLE_ELEMENT_METHODS) {
		const descriptor = originalDomState.elementMethods[method];
		if (descriptor) {
			Object.defineProperty(window.HTMLElement.prototype, method, descriptor);
		} else {
			Reflect.deleteProperty(window.HTMLElement.prototype, method);
		}
	}
}

function resetDocumentBody() {
	for (const { name } of Array.from(document.body.attributes)) {
		document.body.removeAttribute(name);
	}
}

beforeAll(() => {
	// Re-enable React's act environment per file because @testing-library/react only
	// registers its module-level beforeAll/afterAll once per worker when isolate: false,
	// and its afterAll resets IS_REACT_ACT_ENVIRONMENT after the first file finishes.
	globalRecord.IS_REACT_ACT_ENVIRONMENT = true;
	restoreDomGlobals();
	resetDocumentBody();
	server.listen({
		onUnhandledFrame: ({ frame }) => {
			if (frame instanceof HttpNetworkFrame) {
				const { request } = frame.data;
				throw new Error(
					`No request handler found for ${request.method} ${request.url}`,
				);
			}
		},
	});
});
afterEach(() => {
	// Explicit cleanup is required when isolate: false because @testing-library/react
	// only auto-registers afterEach(cleanup) on its initial module evaluation per worker.
	cleanup();
	globalRecord.IS_REACT_ACT_ENVIRONMENT = true;
	toast.dismiss();
	server.resetHandlers();
	// Reset the UI settings singleton to ensure tests don't share cached state
	uiSettings.reset();
	resetDocumentBody();
	window.history.replaceState({}, "", "/");
});
afterAll(() => {
	server.close();
	vi.useRealTimers();
	resetDocumentBody();
	restoreDomGlobals();
	globalRecord.IS_REACT_ACT_ENVIRONMENT =
		originalDomState.isReactActEnvironment;
});

expect.extend(matchers);

// Mock matchMedia
Object.defineProperty(window, "matchMedia", {
	writable: true,
	value: vi.fn().mockImplementation((query: string) => ({
		matches: false,
		media: query,
		onchange: null,
		addListener: vi.fn(), // deprecated
		removeListener: vi.fn(), // deprecated
		addEventListener: vi.fn(),
		removeEventListener: vi.fn(),
		dispatchEvent: vi.fn(),
	})),
});

// Mock @tanstack/router-devtools
vi.mock("@tanstack/router-devtools", () => ({
	TanStackRouterDevtools: () => null,
}));

// Mock @tanstack/react-query-devtools
vi.mock("@tanstack/react-query-devtool", () => ({
	ReactQueryDevtools: () => null,
}));

vi.stubGlobal("scrollTo", vi.fn());

class ResizeObserverMock {
	observe() {}
	unobserve() {}
	disconnect() {}
}
vi.stubGlobal("ResizeObserver", ResizeObserverMock);

// Mock localStorage
const localStorageMock: Storage = {
	key: vi.fn(),
	length: 0,
	getItem: vi.fn(),
	setItem: vi.fn(),
	removeItem: vi.fn(),
	clear: vi.fn(),
};
vi.stubGlobal("localStorage", localStorageMock);

// Mock sessionStorage
const sessionStorageMock: Storage = {
	key: vi.fn(),
	length: 0,
	getItem: vi.fn(),
	setItem: vi.fn(),
	removeItem: vi.fn(),
	clear: vi.fn(),
};
vi.stubGlobal("sessionStorage", sessionStorageMock);

// Mock Amplitude analytics
vi.mock("@amplitude/analytics-browser", () => ({
	init: vi.fn(),
	track: vi.fn(),
}));

Element.prototype.getBoundingClientRect = vi.fn(() => ({
	width: 500,
	height: 300,
	top: 0,
	left: 0,
	bottom: 0,
	right: 0,
	x: 0,
	y: 0,
	toJSON: () => {},
}));

// jsdom reports 0 for layout dimensions, which makes virtualized lists measure
// their scroll element as empty and render no items
Object.defineProperties(HTMLElement.prototype, {
	offsetWidth: { configurable: true, value: 500 },
	offsetHeight: { configurable: true, value: 300 },
	// Vertical virtualizers read clientHeight; leave clientWidth to layout mocks.
	clientHeight: { configurable: true, value: 300 },
});
