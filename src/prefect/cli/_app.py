"""Prefect CLI powered by cyclopts."""

import asyncio
import sys
from typing import Annotated, Optional

import cyclopts
from rich.console import Console
from rich.theme import Theme

_THEME = Theme({"prompt.choices": "bold blue"})


_app = cyclopts.App(
    name="prefect",
    help="Prefect CLI for workflow orchestration.",
    help_flags=["--help"],
    version_flags=[],
    # cyclopts exits with code 2 on usage errors. Raise them to `_run_cli`
    # instead, which keeps the CLI's exit code for usage errors at 1.
    exit_on_error=False,
)

_app.meta.group_parameters = cyclopts.Group("Session Parameters", sort_key=0)
# Root callback arguments are parsed by `_app.meta`. Help handling is deferred
# to `_app` so command-specific help can reach lazily loaded subcommands.
_app.meta.help_flags = []

# Global console instance, reconfigured by the root callback with
# color_system, soft_wrap, and force_interactive from settings.
console: Console = Console(highlight=False, theme=_THEME)


def _ensure_utf8_stdio() -> None:
    """Make stdout/stderr able to encode the CLI's Unicode output.

    On Windows consoles using a legacy code page (e.g. cp1252), writing
    characters such as the braille frames of Rich's progress spinners
    raises `UnicodeEncodeError: 'charmap' codec can't encode ...` and
    aborts the command. Reconfiguring the standard streams to UTF-8 with
    `errors="replace"` keeps output readable instead of crashing.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = getattr(stream, "encoding", None)
        if encoding is None or encoding.lower().replace("-", "") == "utf8":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            continue


def is_interactive() -> bool:
    """Check if the CLI should prompt for input.

    After the root callback runs, console.is_interactive reflects
    both the --prompt/--no-prompt flag and the PREFECT_CLI_PROMPT setting
    (via Console's force_interactive parameter).
    """
    return console.is_interactive


@_app.meta.default
def _root_callback(
    *tokens: Annotated[str, cyclopts.Parameter(show=False, allow_leading_hyphen=True)],
    profile: Annotated[
        Optional[str],
        cyclopts.Parameter("--profile", help="Select a profile for this CLI run."),
    ] = None,
    prompt: Annotated[
        Optional[bool],
        cyclopts.Parameter("--prompt", help="Toggle interactive prompts."),
    ] = None,
):
    """Prefect CLI for workflow orchestration."""
    _setup_and_run(tokens, profile=profile, prompt=prompt)


def _setup_and_run(
    tokens: tuple[str, ...],
    *,
    profile: Optional[str] = None,
    prompt: Optional[bool] = None,
) -> None:
    """Environment setup and command dispatch."""
    global console
    import prefect.context
    from prefect.logging.configuration import setup_logging
    from prefect.settings import get_current_settings

    def _run_with_settings() -> None:
        global console

        settings = get_current_settings()
        prompt_value = prompt if prompt is not None else settings.cli.prompt

        console = Console(
            highlight=False,
            color_system="auto" if settings.cli.colors else None,
            theme=_THEME,
            soft_wrap=not settings.cli.wrap_lines,
            force_interactive=prompt_value,
        )

        if not settings.testing.test_mode:
            setup_logging()

        # asyncio's default policy already uses ProactorEventLoop on Windows;
        # the policy classes are deprecated in 3.14+ and removed in 3.16
        if sys.platform == "win32" and sys.version_info < (3, 14):
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        if tokens == ("--help",):
            _app(())
            return

        _app(_normalize_command_names(tokens))

    if profile and prefect.context.get_settings_context().profile.name != profile:
        try:
            with prefect.context.use_profile(
                profile, override_environment_variables=True
            ):
                _run_with_settings()
        except KeyError:
            print(f"Unknown profile {profile!r}.", file=sys.stderr)
            sys.exit(1)
    else:
        _run_with_settings()


# Short flags that need rewriting before cyclopts meta parses them.
# Cyclopts meta processes ALL tokens, so a short flag like -p would be
# greedily consumed as --profile even when it appears after a subcommand
# (where it means --pool).  We rewrite top-level short flags to their
# long form before cyclopts sees them; subcommand flags pass through.
_TOP_LEVEL_SHORT_FLAGS = {"-p": "--profile"}

# Multi-character short flags (e.g. -jv, -cl) that typer/click accept
# but cyclopts splits into stacked single-char flags (-j -v).  These
# are rewritten to their long forms before cyclopts parses them.
_MULTICHAR_SHORT_FLAGS = {
    "-jv": "--job-variable",
    "-cl": "--concurrency-limit",
}


def _normalize_top_level_flags(args: list[str]) -> list[str]:
    """Rewrite short flags to long form when they appear before the command.

    Only rewrites flags that appear before the first non-flag token (the
    command name).  After the command, all tokens pass through unchanged
    so subcommand flags like `worker start -p pool` are not affected.
    """
    result = []
    seen_command = False
    for token in args:
        if seen_command:
            result.append(_MULTICHAR_SHORT_FLAGS.get(token, token))
        elif token in _TOP_LEVEL_SHORT_FLAGS:
            result.append(_TOP_LEVEL_SHORT_FLAGS[token])
        elif not token.startswith("-"):
            seen_command = True
            result.append(token)
        else:
            result.append(token)
    return result


def _command_name_key(name: str) -> str:
    return name.replace("-", "").replace("_", "").lower()


def _normalize_command_names(tokens: tuple[str, ...]) -> tuple[str, ...]:
    """Rewrite each command name to the registered name it matches.

    cyclopts 4 matched command names with `-` and `_` removed and case
    ignored, so `prefect work_pool ls` ran `prefect work-pool ls`. cyclopts 5
    requires exact names, so the CLI does this matching itself. Matching stops
    at the first token that is an option or does not match a command.
    """
    result = list(tokens)
    app = _app
    for i, token in enumerate(result):
        if token.startswith("-"):
            break
        names = [name for name in app if not name.startswith("-")]
        if token not in names:
            matches = [
                name
                for name in names
                if _command_name_key(name) == _command_name_key(token)
            ]
            if len(matches) != 1:
                break
            result[i] = token = matches[0]
        app = app[token]
    return tuple(result)


def _run_cli(args: list[str]) -> None:
    """Run the CLI with `args`, exiting with code 1 on usage errors."""
    try:
        _app.meta(_normalize_top_level_flags(args))
    except cyclopts.CycloptsError:
        # cyclopts prints the error before raising it
        raise SystemExit(1)


def app() -> None:
    """Entry point that invokes the meta app for global option handling."""
    _ensure_utf8_stdio()

    args = sys.argv[1:]
    if args == ["--help"]:
        args = []

    # Fast path: --version / -v prints just the version string and exits
    # without loading settings, logging, or heavy imports.  We can't use
    # cyclopts' version_flags because subcommands like `deploy` and
    # `flow serve` also accept --version as a parameter.
    if args and args[0] in ("--version", "-v"):
        import prefect

        print(prefect.__version__)
        raise SystemExit(0)

    from pydantic_settings.exceptions import SettingsError

    try:
        _run_cli(args)
    except SettingsError as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(1)


# =============================================================================
# Lazy command registrations (cyclopts native lazy loading)
# =============================================================================
# Each string is resolved only when the command is actually invoked,
# avoiding the cost of importing all 29 command modules at startup.

_app.command(
    "prefect.cli.deploy:deploy_app",
    name="deploy",
    help="Create and manage deployments.",
)
_app.command(
    "prefect.cli.deploy:init_app",
    name="init",
    help="Initialize a Prefect project.",
)
_app.command(
    "prefect.cli.flow:flow_app",
    name="flow",
    alias="flows",
    help="View and serve flows.",
)
_app.command(
    "prefect.cli.flow_run:flow_run_app",
    name="flow-run",
    alias="flow-runs",
    help="Interact with flow runs.",
)
_app.command(
    "prefect.cli.deployment:deployment_app",
    name="deployment",
    alias="deployments",
    help="Manage deployments.",
)
_app.command(
    "prefect.cli.server:server_app",
    name="server",
    help="Start a Prefect server instance and interact with the database.",
)
_app.command(
    "prefect.cli.worker:worker_app",
    name="worker",
    help="Start and interact with workers.",
)
_app.command(
    "prefect.cli.shell:shell_app",
    name="shell",
    help="Serve and watch shell commands as Prefect flows.",
)
_app.command(
    "prefect.cli.config:config_app",
    name="config",
    help="View and set Prefect settings.",
)
_app.command(
    "prefect.cli.profile:profile_app",
    name="profile",
    alias="profiles",
    help="Select and manage Prefect profiles.",
)
_app.command(
    "prefect.cli.cloud:cloud_app",
    name="cloud",
    help="Authenticate and interact with Prefect Cloud.",
)
_app.command(
    "prefect.cli.work_pool:work_pool_app",
    name="work-pool",
    alias="work-pools",
    help="Manage work pools.",
)
_app.command(
    "prefect.cli.work_queue:work_queue_app",
    name="work-queue",
    alias="work-queues",
    help="Manage work queues.",
)
_app.command(
    "prefect.cli.variable:variable_app",
    name="variable",
    help="Manage variables.",
)
_app.command(
    "prefect.cli.block:block_app",
    name="block",
    alias="blocks",
    help="Manage blocks.",
)
_app.command(
    "prefect.cli.concurrency_limit:concurrency_limit_app",
    name="concurrency-limit",
    alias="concurrency-limits",
    help="Manage task-level concurrency limits.",
)
_app.command(
    "prefect.cli.global_concurrency_limit:global_concurrency_limit_app",
    name="global-concurrency-limit",
    alias="gcl",
    help="Manage global concurrency limits.",
)
_app.command(
    "prefect.cli.artifact:artifact_app",
    name="artifact",
    help="Inspect and delete artifacts.",
)
_app.command(
    "prefect.cli.experimental:experimental_app",
    name="experimental",
    help="Access experimental features (subject to change).",
)
_app.command(
    "prefect.cli.plugins:plugins_app",
    name="plugins",
    help="Plugin system diagnostics.",
)
_app.command(
    "prefect.cli.automation:automation_app",
    name="automation",
    alias="automations",
    help="Manage automations.",
)
_app.command(
    "prefect.cli.events:events_app",
    name="events",
    alias="event",
    help="Stream events.",
)
_app.command(
    "prefect.cli.task:task_app",
    name="task",
    help="Work with task scheduling.",
)
_app.command(
    "prefect.cli.task_run:task_run_app",
    name="task-run",
    alias="task-runs",
    help="View and inspect task runs.",
)
_app.command(
    "prefect.cli.api:api_app",
    name="api",
    help="Interact with the Prefect API.",
)
_app.command(
    "prefect.cli.dashboard:dashboard_app",
    name="dashboard",
    help="Commands for interacting with the Prefect UI.",
)
_app.command(
    "prefect.cli.dev:dev_app",
    name="dev",
    help="Internal Prefect development.",
)
_app.command(
    "prefect.cli.sdk:sdk_app",
    name="sdk",
    help="Manage Prefect SDKs. (beta)",
)
_app.command(
    "prefect.cli.transfer:transfer_app",
    name="transfer",
    help="Transfer resources from one Prefect profile to another.",
)
_app.command(
    "prefect.cli.version:version_app",
    name="version",
    help="Get the current Prefect version and integration information.",
)

_app.register_install_completion_command(
    help="Install shell completion for Prefect.",
)
