import ast
import hashlib
import importlib
import importlib.util
import os
import sys
import threading
import warnings
from collections.abc import Iterable, Sequence
from importlib.abc import Loader, MetaPathFinder
from importlib.machinery import ModuleSpec
from logging import Logger
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional

from prefect.exceptions import ScriptError
from prefect.logging.loggers import get_logger

logger: Logger = get_logger(__name__)

_sys_path_lock: Optional[threading.Lock] = None


def _get_sys_path_lock() -> threading.Lock:
    """Get the global sys.path lock, initializing it if necessary."""
    global _sys_path_lock
    if _sys_path_lock is None:
        _sys_path_lock = threading.Lock()
    return _sys_path_lock


def to_qualified_name(obj: Any) -> str:
    """
    Given an object, returns its fully-qualified name: a string that represents its
    Python import path.

    Args:
        obj (Any): an importable Python object

    Returns:
        str: the qualified name
    """
    return obj.__module__ + "." + obj.__qualname__


def from_qualified_name(name: str) -> Any:
    """
    Import an object given a fully-qualified name.

    Args:
        name: The fully-qualified name of the object to import.

    Returns:
        the imported object

    Examples:
        ```python
        obj = from_qualified_name("random.randint")
        import random
        obj == random.randint
        # True
        ```
    """
    # Try importing it first so we support "module" or "module.sub_module"
    try:
        module = importlib.import_module(name)
        return module
    except ImportError:
        # If no subitem was included raise the import error
        if "." not in name:
            raise

    # Otherwise, we'll try to load it as an attribute of a module
    mod_name, attr_name = name.rsplit(".", 1)
    module = importlib.import_module(mod_name)
    return getattr(module, attr_name)


def load_script_as_module(path: str) -> ModuleType:
    """Execute a script at the given path.

    Sets the module name to a unique identifier to ensure thread safety.
    Uses a lock to safely modify sys.path for relative imports.

    If an exception occurs during execution of the script, a
    `prefect.exceptions.ScriptError` is created to wrap the exception and raised.
    """
    if not path.endswith(".py"):
        raise ValueError(f"The provided path does not point to a python file: {path!r}")

    parent_path = str(Path(path).resolve().parent)
    working_directory = os.getcwd()

    module_name = os.path.splitext(Path(path).name)[0]

    # fall back in case of filenames with the same names as modules
    if module_name in sys.modules:
        # Key on the resolved absolute path (via a short stable hash) so that
        # repeated loads of the same file reuse the same `sys.modules` slot
        # rather than leaking a fresh entry every call. Previously this used
        # `id(path)`, which is the identity of the Python string argument --
        # fresh on every call site -- so callers that loaded the same file in
        # a loop grew `sys.modules` unboundedly.
        path_digest = hashlib.sha1(
            str(Path(path).resolve()).encode("utf-8")
        ).hexdigest()[:16]
        module_name = f"__prefect_loader_{path_digest}__"

    spec = importlib.util.spec_from_file_location(
        module_name,
        path,
        submodule_search_locations=[parent_path, working_directory],
    )
    if TYPE_CHECKING:
        assert spec is not None
        assert spec.loader is not None

    module = importlib.util.module_from_spec(spec)

    try:
        with _get_sys_path_lock():
            sys.path.insert(0, working_directory)
            sys.path.insert(0, parent_path)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                # Match the import system: drop a module whose execution failed so
                # later imports of the same name re-run it instead of getting a
                # half-run module
                if sys.modules.get(module_name) is module:
                    del sys.modules[module_name]
                raise
    except Exception as exc:
        raise ScriptError(user_exc=exc, path=path) from exc

    return module


def load_module(module_name: str) -> ModuleType:
    """
    Import a module with support for relative imports within the module.
    """
    # Ensure relative imports within the imported module work if the user is in the
    # correct working directory
    working_directory = os.getcwd()
    sys.path.insert(0, working_directory)

    try:
        return importlib.import_module(module_name)
    finally:
        sys.path.remove(working_directory)


def import_object(import_path: str) -> Any:
    """
    Load an object from an import path.

    Import paths can be formatted as one of:
    - module.object
    - module:object
    - /path/to/script.py:object
    - module:object.method
    - /path/to/script.py:object.method

    This function is not thread safe as it modifies the 'sys' module during execution.
    """
    if ".py:" in import_path:
        script_path, object_path = import_path.rsplit(":", 1)
        module = load_script_as_module(script_path)
    else:
        if ":" in import_path:
            module_name, object_path = import_path.rsplit(":", 1)
        elif "." in import_path:
            module_name, object_path = import_path.rsplit(".", 1)
        else:
            raise ValueError(
                f"Invalid format for object import. Received {import_path!r}."
            )

        module = load_module(module_name)

    # Handle nested object/method access
    parts = object_path.split(".")
    obj = module
    for part in parts:
        obj = getattr(obj, part)

    return obj


class DelayedImportErrorModule(ModuleType):
    """
    A fake module returned by `lazy_import` when the module cannot be found. When any
    of the module's attributes are accessed, we will throw a `ModuleNotFoundError`.

    Adapted from [lazy_loader][1]

    [1]: https://github.com/scientific-python/lazy_loader
    """

    def __init__(self, error_message: str, help_message: Optional[str] = None) -> None:
        self.__error_message = error_message
        if not help_message:
            help_message = "Import errors for this module are only reported when used."
        super().__init__("DelayedImportErrorModule", help_message)

    def __getattr__(self, attr: str) -> Any:
        if attr == "__file__":  # not set but should result in an attribute error?
            return super().__getattr__(attr)
        raise ModuleNotFoundError(self.__error_message)


def lazy_import(
    name: str, error_on_import: bool = False, help_message: Optional[str] = None
) -> ModuleType:
    """
    Create a lazily-imported module to use in place of the module of the given name.
    Use this to retain module-level imports for libraries that we don't want to
    actually import until they are needed.

    NOTE: Lazy-loading a subpackage can cause the subpackage to be imported
    twice if another non-lazy import also imports the subpackage. For example,
    using both `lazy_import("docker.errors")` and `import docker.errors` in the
    same codebase will import `docker.errors` twice and can lead to unexpected
    behavior, e.g. type check failures and import-time side effects running
    twice.

    Adapted from the [Python documentation][1] and [lazy_loader][2]

    [1]: https://docs.python.org/3/library/importlib.html#implementing-lazy-imports
    [2]: https://github.com/scientific-python/lazy_loader
    """

    try:
        return sys.modules[name]
    except KeyError:
        pass

    if "." in name:
        warnings.warn(
            "Lazy importing subpackages can lead to unexpected behavior.",
            RuntimeWarning,
        )

    spec = importlib.util.find_spec(name)

    if spec is None:
        import_error_message = f"No module named '{name}'.\n{help_message}"

        if error_on_import:
            raise ModuleNotFoundError(import_error_message)

        return DelayedImportErrorModule(import_error_message, help_message)

    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module

    if TYPE_CHECKING:
        assert spec.loader is not None
    loader = importlib.util.LazyLoader(spec.loader)
    loader.exec_module(module)

    return module


class AliasedModuleDefinition(NamedTuple):
    """
    A definition for the `AliasedModuleFinder`.

    Args:
        alias: The import name to create
        real: The import name of the module to reference for the alias
        callback: A function to call when the alias module is loaded
    """

    alias: str
    real: str
    callback: Optional[Callable[[str], None]]


class AliasedModuleFinder(MetaPathFinder):
    def __init__(self, aliases: Iterable[AliasedModuleDefinition]):
        """
        See `AliasedModuleDefinition` for alias specification.

        Aliases apply to all modules nested within an alias.
        """
        self.aliases: list[AliasedModuleDefinition] = list(aliases)

    def find_spec(
        self,
        fullname: str,
        path: Optional[Sequence[str]] = None,
        target: Optional[ModuleType] = None,
    ) -> Optional[ModuleSpec]:
        """
        The fullname is the imported path, e.g. "foo.bar". If there is an alias "phi"
        for "foo" then on import of "phi.bar" we will find the spec for "foo.bar" and
        create a new spec for "phi.bar" that points to "foo.bar".
        """
        for alias, real, callback in self.aliases:
            if fullname.startswith(alias):
                # Retrieve the spec of the real module
                real_spec = importlib.util.find_spec(fullname.replace(alias, real, 1))
                assert real_spec is not None
                # Create a new spec for the alias
                return ModuleSpec(
                    fullname,
                    AliasedModuleLoader(fullname, callback, real_spec),
                    origin=real_spec.origin,
                    is_package=real_spec.submodule_search_locations is not None,
                )


class AliasedModuleLoader(Loader):
    def __init__(
        self,
        alias: str,
        callback: Optional[Callable[[str], None]],
        real_spec: ModuleSpec,
    ):
        self.alias = alias
        self.callback = callback
        self.real_spec = real_spec

    def exec_module(self, module: ModuleType) -> None:
        root_module = importlib.import_module(self.real_spec.name)
        if self.callback is not None:
            self.callback(self.alias)
        sys.modules[self.alias] = root_module


def safe_load_namespace(
    source_code: str, filepath: Optional[str] = None
) -> dict[str, Any]:
    """
    Safely load a namespace from source code, optionally handling relative imports.

    If a `filepath` is provided, `sys.path` is modified to support relative imports.
    Changes to `sys.path` are reverted after completion, but this function is not thread safe
    and use of it in threaded contexts may result in undesirable behavior.

    Args:
        source_code: The source code to load
        filepath: Optional file path of the source code. If provided, enables relative imports.

    Returns:
        The namespace loaded from the source code.
    """
    return _safe_load_namespace(source_code, filepath)


def _safe_load_namespace(
    source_code: str,
    filepath: str | None = None,
    *,
    async_entrypoint: ast.AsyncFunctionDef | None = None,
    handle_entrypoint: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Load definitions, optionally handling an entrypoint in the async pass."""
    parsed_code = ast.parse(source_code)

    namespace: dict[str, Any] = {"__name__": "prefect_safe_namespace_loader"}

    # Remove the body of the if __name__ == "__main__": block
    new_body = [node for node in parsed_code.body if not _is_main_block(node)]
    parsed_code.body = new_body

    temp_module = None
    original_sys_path = None

    if filepath:
        # Setup for relative imports
        file_dir = os.path.dirname(os.path.abspath(filepath))
        package_name = os.path.basename(file_dir)
        parent_dir = os.path.dirname(file_dir)

        # Save original sys.path and modify it
        original_sys_path = sys.path.copy()
        sys.path.insert(0, parent_dir)
        sys.path.insert(0, file_dir)

        # Create a temporary module for import context
        temp_module = ModuleType(package_name)
        temp_module.__file__ = filepath
        temp_module.__package__ = package_name

        # Create a spec for the module
        temp_module.__spec__ = ModuleSpec(package_name, None)
        temp_module.__spec__.loader = None
        temp_module.__spec__.submodule_search_locations = [file_dir]

    try:
        for node in parsed_code.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module_name = alias.name
                    as_name = alias.asname or module_name
                    try:
                        namespace[as_name] = importlib.import_module(module_name)
                        logger.debug("Successfully imported %s", module_name)
                    except ImportError as e:
                        logger.debug(f"Failed to import {module_name}: {e}")
            elif isinstance(node, ast.ImportFrom):
                module_name = node.module or ""
                if filepath:
                    try:
                        if node.level > 0:
                            # For relative imports, use the parent package to inform the import
                            if TYPE_CHECKING:
                                assert temp_module is not None
                                assert temp_module.__package__ is not None
                            package_parts = temp_module.__package__.split(".")
                            if len(package_parts) < node.level:
                                raise ImportError(
                                    "Attempted relative import beyond top-level package"
                                )
                            parent_package = ".".join(
                                package_parts[: (1 - node.level)]
                                if node.level > 1
                                else package_parts
                            )
                            module = importlib.import_module(
                                f".{module_name}" if module_name else "",
                                package=parent_package,
                            )
                        else:
                            # Absolute imports are handled as normal
                            module = importlib.import_module(module_name)

                        for alias in node.names:
                            name = alias.name
                            asname = alias.asname or name
                            if name == "*":
                                # Handle 'from module import *'
                                module_dict = {
                                    k: v
                                    for k, v in module.__dict__.items()
                                    if not k.startswith("_")
                                }
                                namespace.update(module_dict)
                            else:
                                try:
                                    attribute = getattr(module, name)
                                    namespace[asname] = attribute
                                except AttributeError as e:
                                    logger.debug(
                                        "Failed to retrieve %s from %s: %s",
                                        name,
                                        module_name,
                                        e,
                                    )
                    except ImportError as e:
                        logger.debug("Failed to import from %s: %s", module_name, e)
                else:
                    # Handle as absolute import when no filepath is provided
                    try:
                        module = importlib.import_module(module_name)
                        for alias in node.names:
                            name = alias.name
                            asname = alias.asname or name
                            if name == "*":
                                # Handle 'from module import *'
                                module_dict = {
                                    k: v
                                    for k, v in module.__dict__.items()
                                    if not k.startswith("_")
                                }
                                namespace.update(module_dict)
                            else:
                                try:
                                    attribute = getattr(module, name)
                                    namespace[asname] = attribute
                                except AttributeError as e:
                                    logger.debug(
                                        "Failed to retrieve %s from %s: %s",
                                        name,
                                        module_name,
                                        e,
                                    )
                    except ImportError as e:
                        logger.debug("Failed to import from %s: %s", module_name, e)
        # Handle local definitions in source order. The selected async
        # entrypoint is evaluated by the caller at its source position, so
        # defaults and decorator arguments keep their order relative to other
        # definitions. When annotations are postponed, definitions needed to
        # resolve the entrypoint's annotations are loaded just before it.
        definitions = parsed_code.body
        preload_postponed = (
            async_entrypoint is not None
            and handle_entrypoint is not None
            and _has_postponed_annotations(parsed_code)
        )
        annotation_names: set[str] = set()
        if preload_postponed and async_entrypoint is not None:
            annotation_names = _annotation_names(async_entrypoint)
        preloaded: set[int] = set()
        for node in definitions:
            if id(node) in preloaded:
                continue
            if (
                isinstance(node, ast.AsyncFunctionDef)
                and async_entrypoint is not None
                and node.name == async_entrypoint.name
                and node.lineno == async_entrypoint.lineno
                and handle_entrypoint is not None
            ):
                if preload_postponed and annotation_names:
                    preloaded |= _preload_annotations(
                        definitions, node, annotation_names, namespace
                    )
                handle_entrypoint(namespace)
                continue
            if isinstance(
                node,
                (
                    ast.ClassDef,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.Assign,
                    ast.AnnAssign,
                ),
            ):
                _exec_definition(node, namespace)

    finally:
        # Restore original sys.path if it was modified
        if original_sys_path:
            sys.path[:] = original_sys_path

    return namespace


def _exec_definition(node: ast.stmt, namespace: dict[str, Any]) -> bool:
    try:
        code = compile(
            ast.Module(body=[node], type_ignores=[]),
            filename="<ast>",
            mode="exec",
        )
        exec(code, namespace)
    except Exception as e:
        logger.debug("Failed to compile: %s", e)
        return False
    return True


def _preload_annotations(
    definitions: list[ast.stmt],
    entrypoint: ast.stmt,
    annotation_names: set[str],
    namespace: dict[str, Any],
) -> set[int]:
    """Load later definitions that deferred annotations of the entrypoint need.

    The dependency closure is collected first so transitive dependencies such as
    `Alias = ActualType; ActualType = int` are included, then the selected
    definitions are executed in source order. A definition that reads a name a
    later definition binds is retried after that definition runs.
    """
    candidates = [
        node
        for node in definitions
        if node.lineno > entrypoint.lineno
        and isinstance(node, (ast.ClassDef, ast.Assign, ast.AnnAssign))
    ]
    needed = set(annotation_names)
    changed = True
    while changed:
        changed = False
        for node in candidates:
            if _bound_names(node) & needed:
                refs = _referenced_names(node)
                if not refs <= needed:
                    needed |= refs
                    changed = True
    remaining = [node for node in candidates if _bound_names(node) & needed]
    preloaded: set[int] = set()
    progress = True
    while progress:
        progress = False
        for node in remaining:
            if id(node) in preloaded:
                continue
            if _exec_definition(node, namespace):
                preloaded.add(id(node))
                progress = True
    return preloaded


def _has_postponed_annotations(parsed_code: ast.Module) -> bool:
    # Python 3.14 defers annotations implicitly (PEP 649), so no future import
    # is required for annotations to resolve against the final module namespace.
    if sys.version_info >= (3, 14):
        return True
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in parsed_code.body
    )


def _referenced_names(node: ast.AST) -> set[str]:
    return {
        child.id
        for child in ast.walk(node)
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
    }


def _annotation_names(func_def: ast.AsyncFunctionDef) -> set[str]:
    annotations: list[ast.expr] = []
    args = func_def.args
    for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
        if arg.annotation is not None:
            annotations.append(arg.annotation)
    for arg in (args.vararg, args.kwarg):
        if arg is not None and arg.annotation is not None:
            annotations.append(arg.annotation)
    if func_def.returns is not None:
        annotations.append(func_def.returns)

    names: set[str] = set()
    for annotation in annotations:
        for child in ast.walk(annotation):
            if isinstance(child, ast.Name):
                names.add(child.id)
    return names


def _bound_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.ClassDef):
        return {node.name}
    if isinstance(node, ast.AnnAssign):
        return {node.target.id} if isinstance(node.target, ast.Name) else set()
    if isinstance(node, ast.Assign):
        return {target.id for target in node.targets if isinstance(target, ast.Name)}
    return set()


def _is_main_block(node: ast.AST):
    """
    Check if the node is an `if __name__ == "__main__":` block.
    """
    if isinstance(node, ast.If):
        try:
            # Check if the condition is `if __name__ == "__main__":`
            if (
                isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__"
                and isinstance(node.test.comparators[0], ast.Constant)
                and node.test.comparators[0].value == "__main__"
            ):
                return True
        except AttributeError:
            pass
    return False
