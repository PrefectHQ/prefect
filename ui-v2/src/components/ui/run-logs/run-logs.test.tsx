import { fireEvent, render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { createFakeLog, createFakeTaskRun } from "@/mocks";
import { RunLogs } from ".";

describe("RunLogs", () => {
	it("should display a log level badge", () => {
		const logs = [
			createFakeLog({ level: 50 }),
			createFakeLog({ level: 40 }),
			createFakeLog({ level: 30 }),
			createFakeLog({ level: 20 }),
			createFakeLog({ level: 10 }),
			createFakeLog({ level: 0 }),
		];
		const mockBottomReached = vi.fn();
		const screen = render(
			<RunLogs
				logs={logs}
				onBottomReached={mockBottomReached}
				virtualize={false}
			/>,
		);

		expect(screen.getByText("CRITICAL")).toBeVisible();
		expect(screen.getByText("ERROR")).toBeVisible();
		expect(screen.getByText("WARNING")).toBeVisible();
		expect(screen.getByText("INFO")).toBeVisible();
		expect(screen.getByText("DEBUG")).toBeVisible();

		// Scroll to the bottom to see the last log
		fireEvent.scroll(screen.getByRole("log"), { target: { scrollTop: 500 } });
		expect(screen.getByText("CUSTOM")).toBeVisible();

		// Check that onBottomReached is called
		expect(mockBottomReached).toHaveBeenCalled();
	});

	it("should display a log message", () => {
		const log = createFakeLog({ message: "Hello, world!" });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("Hello, world!")).toBeVisible();
	});

	it("should render URLs in log messages as clickable links", () => {
		const log = createFakeLog({
			message: "Visit https://example.com for details",
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		const link = screen.getByRole("link", { name: "https://example.com" });
		expect(link).toBeVisible();
		expect(link).toHaveAttribute("href", "https://example.com");
		expect(link).toHaveAttribute("target", "_blank");
		expect(link).toHaveAttribute("rel", "noopener noreferrer");
	});

	it("should display a log day and time", () => {
		const log = createFakeLog({ timestamp: "2021-01-01T00:00:00.000Z" });
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("Jan 1, 2021")).toBeVisible();
		expect(screen.getByText("12:00:00 AM")).toBeVisible();
	});

	it("should display a task name and logger name", () => {
		const log = createFakeLog({
			name: "prefect.test_logger",
		});
		const taskRun = createFakeTaskRun({
			name: "test_task",
		});
		const screen = render(
			<RunLogs
				logs={[log]}
				taskRun={taskRun}
				onBottomReached={vi.fn()}
				virtualize={false}
			/>,
		);

		expect(screen.getByText("test_task")).toBeVisible();
		expect(screen.getByText("prefect.test_logger")).toBeVisible();
	});

	it("should display per-log task names from taskRunNames map", () => {
		const taskLogA = createFakeLog({
			name: "prefect.task_runs",
			message: "from task a",
			task_run_id: "task-run-a",
		});
		const taskLogB = createFakeLog({
			name: "prefect.task_runs",
			message: "from task b",
			task_run_id: "task-run-b",
		});
		const flowLog = createFakeLog({
			name: "prefect.flow_runs",
			message: "from flow",
			task_run_id: null,
		});
		const screen = render(
			<RunLogs
				logs={[taskLogA, taskLogB, flowLog]}
				taskRunNames={{
					"task-run-a": "my_task-aaa",
					"task-run-b": "my_task-bbb",
				}}
				onBottomReached={vi.fn()}
				virtualize={false}
			/>,
		);

		const items = screen.getAllByRole("listitem");
		expect(items).toHaveLength(3);
		expect(items[0]).toHaveTextContent("my_task-aaa");
		expect(items[0]).toHaveTextContent("prefect.task_runs");
		expect(items[1]).toHaveTextContent("my_task-bbb");
		expect(items[1]).toHaveTextContent("prefect.task_runs");
		expect(items[2]).not.toHaveTextContent("my_task-aaa");
		expect(items[2]).not.toHaveTextContent("my_task-bbb");
		expect(items[2]).toHaveTextContent("prefect.flow_runs");
	});

	it("should show multiple day dividers when there are logs from different days", () => {
		const log1 = createFakeLog({ timestamp: "2021-01-01T00:00:00.000Z" });
		const log2 = createFakeLog({ timestamp: "2021-01-02T00:00:00.000Z" });
		const screen = render(
			<RunLogs
				logs={[log1, log2]}
				onBottomReached={vi.fn()}
				virtualize={false}
			/>,
		);

		expect(screen.getByText("Jan 1, 2021")).toBeVisible();
		expect(screen.getByText("Jan 2, 2021")).toBeVisible();
	});

	it("should collapse traceback frames by default and expand them on click", () => {
		const log = createFakeLog({
			message: [
				"Encountered exception during execution:",
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in my_flow',
				"    raise ValueError('broken')",
				"ValueError: broken",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByText("Encountered exception during execution:"),
		).toBeVisible();
		expect(screen.getByText("ValueError: broken")).toBeVisible();
		expect(screen.queryByText(/raise ValueError/)).not.toBeInTheDocument();

		fireEvent.click(screen.getByRole("button", { name: /show traceback/i }));

		expect(screen.getByText(/raise ValueError/)).toBeVisible();
		const expandedLeadingMessage = screen.getByText(
			"Encountered exception during execution:",
		);
		const hideButton = screen.getByRole("button", {
			name: /hide traceback/i,
		});
		expect(
			expandedLeadingMessage.compareDocumentPosition(hideButton) &
				Node.DOCUMENT_POSITION_FOLLOWING,
		).toBeTruthy();

		fireEvent.click(screen.getByRole("button", { name: /hide traceback/i }));

		expect(screen.queryByText(/raise ValueError/)).not.toBeInTheDocument();
		expect(screen.getByText("ValueError: broken")).toBeVisible();
	});

	it("should preserve ANSI rendering in expanded tracebacks", () => {
		const esc = String.fromCharCode(27);
		const log = createFakeLog({
			message: [
				"Encountered exception during execution:",
				"Traceback (most recent call last):",
				`${esc}[31m  File "/app/flow.py", line 12, in my_flow${esc}[0m`,
				"    raise ValueError('broken')",
				"ValueError: broken",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		fireEvent.click(screen.getByRole("button", { name: /show traceback/i }));

		const tracebackLine = screen.getByText(/File "\/app\/flow.py"/);
		expect(tracebackLine).toHaveClass("text-red-600", "dark:text-red-500");
	});

	it("should recognize exception-group tracebacks", () => {
		const log = createFakeLog({
			message: [
				"+ Exception Group Traceback (most recent call last):",
				'  |   File "/app/flow.py", line 12, in run',
				'  |     raise ExceptionGroup("broken", [])',
				"  | ExceptionGroup: broken (1 sub-exception)",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByRole("button", { name: /show traceback/i }),
		).toBeVisible();
	});

	it("should retain multiline exception details when collapsed", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in run',
				'    raise ValueError("summary\\ndetail one")',
				"ValueError: summary",
				"detail one",
				"detail two",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("ValueError: summary")).toBeVisible();
		expect(screen.getByText("detail one")).toBeVisible();
		expect(screen.getByText("detail two")).toBeVisible();
		expect(screen.queryByText(/raise ValueError/)).not.toBeInTheDocument();

		fireEvent.click(screen.getByRole("button", { name: /show traceback/i }));

		expect(screen.getByText(/raise ValueError/)).toBeVisible();
		expect(screen.getByText("detail one")).toBeVisible();
		expect(screen.getByText("detail two")).toBeVisible();
	});

	it("should retain exception-group summaries when collapsed", () => {
		const log = createFakeLog({
			message: [
				"+ Exception Group Traceback (most recent call last):",
				'  |   File "/app/flow.py", line 12, in run',
				'  |     raise ExceptionGroup("broken", [first, second])',
				"  | ExceptionGroup: broken (2 sub-exceptions)",
				"  +-+---------------- 1 ----------------",
				"    | Traceback (most recent call last):",
				'    |   File "/app/first.py", line 3, in first',
				"    | ValueError: first failure",
				"    +---------------- 2 ----------------",
				"    | Traceback (most recent call last):",
				'    |   File "/app/second.py", line 5, in second',
				"    | TypeError: second failure",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText(/ExceptionGroup: broken/)).toBeVisible();
		expect(screen.getByText(/TypeError: second failure/)).toBeVisible();
		expect(screen.getByText(/ValueError: first failure/)).toBeVisible();

		fireEvent.click(screen.getByRole("button", { name: /show traceback/i }));
		expect(screen.getByText(/first\.py/)).toBeVisible();
	});

	it("should retain indented exception details when collapsed", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in run',
				"    raise ParameterTypeError.from_validation_error(exc)",
				"prefect.exceptions.ParameterTypeError: Flow run received invalid parameters:",
				" - name: Field required",
				" - count: Input should be a valid integer",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByText(/Flow run received invalid parameters/),
		).toBeVisible();
		expect(screen.getByText(/name: Field required/)).toBeVisible();
		expect(screen.getByText(/count: Input should be/)).toBeVisible();
		expect(
			screen.queryByText(/raise ParameterTypeError/),
		).not.toBeInTheDocument();
	});

	it("should collapse every traceback in chained exceptions", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/first.py", line 3, in first',
				'    raise ValueError("first")',
				"ValueError: first",
				"",
				"The above exception was the direct cause of the following exception:",
				"",
				"Traceback (most recent call last):",
				'  File "/app/second.py", line 8, in second',
				'    raise RuntimeError("second") from exc',
				"RuntimeError: second",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText("ValueError: first")).toBeVisible();
		expect(screen.getByText("RuntimeError: second")).toBeVisible();
		expect(
			screen.getByText(/direct cause of the following exception/),
		).toBeVisible();
		expect(screen.queryByText(/first\.py/)).not.toBeInTheDocument();
		expect(screen.queryByText(/second\.py/)).not.toBeInTheDocument();

		fireEvent.click(screen.getByRole("button", { name: /show traceback/i }));
		expect(screen.getByText(/first\.py/)).toBeVisible();
		expect(screen.getByText(/second\.py/)).toBeVisible();
	});

	it("should hide exception-group frame source lines when collapsed", () => {
		const log = createFakeLog({
			message: [
				"+ Exception Group Traceback (most recent call last):",
				'  |   File "/app/flow.py", line 12, in run',
				'  |     raise ExceptionGroup("broken", [])',
				"  | ExceptionGroup: broken (1 sub-exception)",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText(/ExceptionGroup: broken/)).toBeVisible();
		expect(screen.queryByText(/raise ExceptionGroup/)).not.toBeInTheDocument();
	});

	it("should collapse tracebacks ending in qualified custom exceptions", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in run',
				'    raise FailedRun("broken")',
				"prefect.exceptions.FailedRun: broken",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByRole("button", { name: /show traceback/i }),
		).toBeVisible();
		expect(screen.getByText(/prefect\.exceptions\.FailedRun/)).toBeVisible();
	});

	it("should collapse tracebacks ending in message-less qualified exceptions", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in run',
				"    raise FailedRun",
				"prefect.exceptions.FailedRun",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByRole("button", { name: /show traceback/i }),
		).toBeVisible();
		expect(screen.getByText("prefect.exceptions.FailedRun")).toBeVisible();
	});

	it("should collapse tracebacks ending in bare built-in exceptions", () => {
		const log = createFakeLog({
			message: [
				"Traceback (most recent call last):",
				'  File "/app/flow.py", line 12, in run',
				"    next(iterator)",
				"StopIteration",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByRole("button", { name: /show traceback/i }),
		).toBeVisible();
		expect(screen.getByText("StopIteration")).toBeVisible();
	});

	it("should collapse tracebacks embedded with a common indentation prefix", () => {
		const log = createFakeLog({
			message: [
				"  Traceback (most recent call last):",
				'    File "/app/flow.py", line 12, in run',
				"      raise ValueError('broken')",
				"  ValueError: broken",
			].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(
			screen.getByRole("button", { name: /show traceback/i }),
		).toBeVisible();
		expect(screen.getByText("ValueError: broken")).toBeVisible();
	});

	it("should not collapse multiline logs without a traceback", () => {
		const log = createFakeLog({
			message: ["first line", "second line", "third line"].join("\n"),
		});
		const screen = render(
			<RunLogs logs={[log]} onBottomReached={vi.fn()} virtualize={false} />,
		);

		expect(screen.getByText(/first line/)).toBeVisible();
		expect(screen.getByText(/second line/)).toBeVisible();
		expect(screen.getByText(/third line/)).toBeVisible();
		expect(
			screen.queryByRole("button", { name: /traceback/i }),
		).not.toBeInTheDocument();
	});
});
