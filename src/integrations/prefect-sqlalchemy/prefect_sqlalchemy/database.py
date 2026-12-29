"""Tasks for querying a database with SQLAlchemy"""

from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from typing import Annotated, Any, Dict, List, Optional, Tuple, Union

import cloudpickle
from pydantic import AfterValidator, ConfigDict, Field
from sqlalchemy import __version__ as SQLALCHEMY_VERSION
from sqlalchemy.engine import Connection, Engine, create_engine
from sqlalchemy.engine.cursor import CursorResult
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.sql import text
from typing_extensions import Literal

from prefect.blocks.abstract import CredentialsBlock, DatabaseBlock
from prefect.utilities.hashing import stable_hash
from prefect_sqlalchemy.credentials import (
    AsyncDriver,
    ConnectionComponents,
)


def check_make_url(url: str) -> str:
    try:
        make_url(str(url))
    except Exception as e:
        raise ValueError(f"Invalid URL: {e}")
    return url


DBUrl = Annotated[str, AfterValidator(check_make_url)]


def _upgrade_pickled_state(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    """Converts state pickled by older versions, a flat copy of ``__dict__``,
    to the layout pydantic's ``__setstate__`` expects."""
    if "__dict__" in data:
        return data
    private = cls.__private_attributes__
    return {
        "__dict__": {k: v for k, v in data.items() if k not in private},
        "__pydantic_fields_set__": {k for k in data if k in cls.model_fields},
        "__pydantic_extra__": {},
        "__pydantic_private__": {
            k: data[k] if k in data else attr.get_default()
            for k, attr in private.items()
        },
    }


class SqlAlchemyConnector(CredentialsBlock, DatabaseBlock):
    """
    Block used to manage authentication with a database using synchronous drivers.

    Upon instantiating, an engine is created and maintained for the life of
    the object until the close method is called.

    It is recommended to use this block as a context manager, which will automatically
    close the engine and its connections when the context is exited.

    It is also recommended that this block is loaded and consumed within a single task
    or flow because if the block is passed across separate tasks and flows,
    the state of the block's connection and cursor could be lost.

    Attributes:
        connection_info: SQLAlchemy URL to create the engine;
            either create from components or create from a string.
        connect_args: The options which will be passed directly to the
            DBAPI's connect() method as additional keyword arguments.
        fetch_size: The number of rows to fetch at a time.

    Example:
        Load stored database credentials and use in context manager:
        ```python
        from prefect_sqlalchemy import SqlAlchemyConnector

        database_block = SqlAlchemyConnector.load("BLOCK_NAME")
        with database_block:
            ...
        ```

        Create table named customers and insert values; then fetch the first 10 rows.
        ```python
        from prefect_sqlalchemy import (
            SqlAlchemyConnector, SyncDriver, ConnectionComponents
        )

        with SqlAlchemyConnector(
            connection_info=ConnectionComponents(
                driver=SyncDriver.SQLITE_PYSQLITE,
                database="prefect.db"
            )
        ) as database:
            database.execute(
                "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);",
            )
            for i in range(1, 42):
                database.execute(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    parameters={"name": "Marvin", "address": f"Highway {i}"},
                )
            results = database.fetch_many(
                "SELECT * FROM customers WHERE name = :name;",
                parameters={"name": "Marvin"},
                size=10
            )
        print(results)
        ```
    """

    _block_type_name = "SQLAlchemy Connector"
    _logo_url = "https://raw.githubusercontent.com/PrefectHQ/prefect/420d0d6a78bb6df1fc18bcf188fdad43c1d22ea9/assets/block-logos/sqlalchemy.png"  # type: ignore
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-sqlalchemy"  # type: ignore
    model_config = ConfigDict(arbitrary_types_allowed=True)

    connection_info: Union[ConnectionComponents, DBUrl] = Field(
        default=...,
        description=(
            "SQLAlchemy URL to create the engine; either create from components "
            "or create from a string."
        ),
    )
    connect_args: Optional[Dict[str, Any]] = Field(
        default=None,
        title="Additional Connection Arguments",
        description=(
            "The options which will be passed directly to the DBAPI's connect() "
            "method as additional keyword arguments."
        ),
    )
    fetch_size: int = Field(
        default=1, description="The number of rows to fetch at a time."
    )

    _engine: Optional[Engine] = None
    _exit_stack: Optional[ExitStack] = None
    _unique_results: Optional[Dict[str, CursorResult]] = None

    def block_initialization(self) -> None:
        """
        Initializes the engine.
        """
        super().block_initialization()

        if isinstance(self.connection_info, ConnectionComponents):
            self._rendered_url = self.connection_info.create_url()
        else:
            self._rendered_url = make_url(str(self.connection_info))
        drivername = self._rendered_url.drivername

        try:
            AsyncDriver(drivername)
            raise ValueError(
                f"The driver {drivername!r} is an async driver. "
                f"Please use `AsyncSqlAlchemyConnector` instead."
            )
        except ValueError as e:
            if "async driver" in str(e):
                raise
            pass

        if self._unique_results is None:
            self._unique_results = {}

        if self._exit_stack is None:
            self._exit_stack = ExitStack()

    def get_engine(self, **create_engine_kwargs: Any) -> Engine:
        """
        Returns an authenticated engine that can be
        used to query from databases.

        If an existing engine exists, return that one.

        Returns:
            The authenticated SQLAlchemy Engine.

        Examples:
            Create a synchronous engine to PostgreSQL using URL params.
            ```python
            from prefect import flow
            from prefect_sqlalchemy import (
                SqlAlchemyConnector, ConnectionComponents, SyncDriver
            )

            @flow
            def sqlalchemy_credentials_flow():
                sqlalchemy_credentials = SqlAlchemyConnector(
                connection_info=ConnectionComponents(
                        driver=SyncDriver.POSTGRESQL_PSYCOPG2,
                        username="prefect",
                        password="prefect_password",
                        database="postgres"
                    )
                )
                print(sqlalchemy_credentials.get_engine())

            sqlalchemy_credentials_flow()
            ```
        """
        if self._engine is not None:
            self.logger.debug("Reusing existing engine.")
            return self._engine

        engine_kwargs = dict(
            url=self._rendered_url,
            connect_args=self.connect_args or {},
            **create_engine_kwargs,
        )
        engine = create_engine(**engine_kwargs)
        self.logger.info("Created a new engine.")

        if self._engine is None:
            self._engine = engine

        return engine

    def get_connection(self, begin: bool = True, **connect_kwargs: Any) -> Connection:
        """
        Returns a connection that can be used to query from databases.

        Args:
            begin: Whether to begin a transaction on the connection; if True, if
                any operations fail, the entire transaction will be rolled back.
            **connect_kwargs: Additional keyword arguments to pass to either
                `engine.begin` or engine.connect`.

        Returns:
            The SQLAlchemy Connection.

        Examples:
            Create a synchronous connection as a context-managed transaction.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            sqlalchemy_connector = SqlAlchemyConnector.load("BLOCK_NAME")
            with sqlalchemy_connector.get_connection(begin=False) as connection:
                connection.execute("SELECT * FROM table LIMIT 1;")
            ```
        """
        engine = self.get_engine()
        if begin:
            connection = engine.begin(**connect_kwargs)
        else:
            connection = engine.connect(**connect_kwargs)
        self.logger.info("Created a new connection.")
        return connection

    def get_client(
        self,
        client_type: Literal["engine", "connection"],
        **get_client_kwargs: Any,
    ) -> Union[Engine, Connection]:
        """
        Returns either an engine or connection that can be used to query from databases.

        Args:
            client_type: Select from either 'engine' or 'connection'.
            **get_client_kwargs: Additional keyword arguments to pass to
                either `get_engine` or `get_connection`.

        Returns:
            The authenticated SQLAlchemy engine or connection.

        Examples:
            Create an engine.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            sqlalchemy_connector = SqlAlchemyConnector.load("BLOCK_NAME")
            engine = sqlalchemy_connector.get_client(client_type="engine")
            ```

            Create a context managed connection.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            sqlalchemy_connector = SqlAlchemyConnector.load("BLOCK_NAME")
            with sqlalchemy_connector.get_client(client_type="connection") as conn:
                ...
            ```
        """
        if client_type == "engine":
            client = self.get_engine(**get_client_kwargs)
        elif client_type == "connection":
            client = self.get_connection(**get_client_kwargs)
        else:
            raise ValueError(
                f"{client_type!r} is not supported; choose from engine or connection."
            )
        return client

    @contextmanager
    def _manage_connection(self, **get_connection_kwargs: Any):
        """Sync context manager for managing connections."""
        with self.get_connection(**get_connection_kwargs) as connection:
            yield connection

    def _execute(
        self,
        connection: Connection,
        *execute_args: Tuple[Any],
        execute_commit: bool = True,
        **execute_kwargs: Any,
    ) -> CursorResult:
        """Execute the statement synchronously."""
        result_set = connection.execute(*execute_args, **execute_kwargs)
        if SQLALCHEMY_VERSION.startswith("2.") and execute_commit:
            connection.commit()
        return result_set

    def _get_result_set(
        self, operation: str, *execute_args: Tuple[Any], **execute_kwargs: Any
    ) -> CursorResult:
        """
        Returns a new or existing result set.

        Args:
            operation: The SQL query or other operation to be executed.
            *execute_args: Args to pass to execute.
            **execute_kwargs: Keyword args to pass to execute.

        Returns:
            The result set from the operation.
        """
        # SQLAlchemy initializes shared type caches during execution, so hashing
        # a TextClause can produce different keys for the same query over time.
        # Keep pickle's parameter type distinctions (e.g. tuple versus list).
        input_hash = stable_hash(
            cloudpickle.dumps(((operation, *execute_args), execute_kwargs))
        )

        if input_hash not in self._unique_results.keys():
            connection = self._exit_stack.enter_context(self.get_connection())
            result_set = self._execute(
                connection,
                text(operation),
                *execute_args,
                execute_commit=False,
                **execute_kwargs,
            )
            self._unique_results[input_hash] = result_set
        else:
            result_set = self._unique_results[input_hash]
        return result_set

    def _reset_cursor_results(self) -> None:
        """
        Closes all the existing cursor results.
        """
        input_hashes = tuple(self._unique_results.keys())
        for input_hash in input_hashes:
            try:
                cursor_result = self._unique_results.pop(input_hash)
                cursor_result.close()
            except Exception as exc:
                self.logger.warning(
                    f"Failed to close connection for input hash {input_hash!r}: {exc}"
                )

    def reset_connections(self) -> None:
        """
        Tries to close all opened connections and their results.

        Examples:
            Resets connections so `fetch_*` methods return new results.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                results = database.fetch_one("SELECT * FROM customers")
                database.reset_connections()
                results = database.fetch_one("SELECT * FROM customers")
            ```
        """
        if self._exit_stack is None:
            self.logger.info("There were no connections to reset.")
            return

        self._reset_cursor_results()
        self._exit_stack.close()
        self.logger.info("Reset opened connections and their results.")

    def fetch_one(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> Tuple[Any]:
        """
        Fetch a single result from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A tuple containing the data returned by the database,
                where each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch a row repeatedly.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                )
                database.execute_many(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    seq_of_parameters=[
                        {"name": "Ford", "address": "Highway 42"},
                        {"name": "Unknown", "address": "Space"},
                        {"name": "Me", "address": "Myway 88"},
                    ],
                )
                results = True
                while results:
                    results = database.fetch_one("SELECT * FROM customers")
                    print(results)
            ```
        """
        result_set = self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        self.logger.debug("Preparing to fetch one row.")
        row = result_set.fetchone()
        return row

    def fetch_many(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        size: Optional[int] = None,
        **execution_options: Any,
    ) -> List[Tuple[Any]]:
        """
        Fetch a limited number of results from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            size: The number of results to return; if None or 0, uses the value of
                `fetch_size` configured on the block.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A list of tuples containing the data returned by the database,
                where each row is a tuple and each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch two rows repeatedly.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                )
                database.execute_many(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    seq_of_parameters=[
                        {"name": "Ford", "address": "Highway 42"},
                        {"name": "Unknown", "address": "Space"},
                        {"name": "Me", "address": "Myway 88"},
                    ],
                )
                results = database.fetch_many("SELECT * FROM customers", size=2)
                print(results)
                results = database.fetch_many("SELECT * FROM customers", size=2)
                print(results)
            ```
        """
        result_set = self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        size = size or self.fetch_size
        self.logger.debug(f"Preparing to fetch {size} rows.")
        rows = result_set.fetchmany(size=size)
        return rows

    def fetch_all(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> List[Tuple[Any]]:
        """
        Fetch all results from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A list of tuples containing the data returned by the database,
                where each row is a tuple and each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch all where name is 'Me'.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                )
                database.execute_many(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    seq_of_parameters=[
                        {"name": "Ford", "address": "Highway 42"},
                        {"name": "Unknown", "address": "Space"},
                        {"name": "Me", "address": "Myway 88"},
                    ],
                )
                results = database.fetch_all(
                    "SELECT * FROM customers WHERE name = :name",
                    parameters={"name": "Me"}
                )
            ```
        """
        result_set = self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        self.logger.debug("Preparing to fetch all rows.")
        rows = result_set.fetchall()
        return rows

    def execute(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> CursorResult:
        """
        Executes an operation on the database.
        This method is intended to be used for operations that do not return data,
        such as INSERT, UPDATE, or DELETE.

        Unlike the fetch methods, this method will always execute the operation
        upon calling.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Examples:
            Create a table and insert one row into it.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                )
                database.execute(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    parameters={"name": "Marvin", "address": "Highway 42"},
                )
            ```
        """
        with self._manage_connection(begin=False) as connection:
            result = self._execute(
                connection,
                text(operation),
                parameters,
                execution_options=execution_options,
            )
        self.logger.info(f"Executed the operation, {operation!r}")
        return result

    def execute_many(
        self,
        operation: str,
        seq_of_parameters: List[Dict[str, Any]],
        **execution_options: Any,
    ) -> CursorResult:
        """
        Executes many operations on the database.
        This method is intended to be used for operations that do not return data,
        such as INSERT, UPDATE, or DELETE.

        Unlike the fetch methods, this method will always execute the operation
        upon calling.

        Args:
            operation: The SQL query or other operation to be executed.
            seq_of_parameters: The sequence of parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Examples:
            Create a table and insert two rows into it.
            ```python
            from prefect_sqlalchemy import SqlAlchemyConnector

            with SqlAlchemyConnector.load("MY_BLOCK") as database:
                database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                )
                database.execute_many(
                    "INSERT INTO customers (name, address) VALUES (:name, :address);",
                    seq_of_parameters=[
                        {"name": "Ford", "address": "Highway 42"},
                        {"name": "Unknown", "address": "Space"},
                        {"name": "Me", "address": "Myway 88"},
                    ],
                )
            ```
        """
        with self._manage_connection(begin=False) as connection:
            result = self._execute(
                connection,
                text(operation),
                seq_of_parameters,
                execution_options=execution_options,
            )
        self.logger.info(
            f"Executed {len(seq_of_parameters)} operations based off {operation!r}."
        )
        return result

    def __enter__(self):
        """
        Start a synchronous database engine upon entry.
        """
        return self

    def __exit__(self, *args):
        """
        Dispose the synchronous database engine upon exit.
        """
        self.close()

    def close(self) -> None:
        """
        Closes sync connections and its cursors.
        """
        try:
            self.reset_connections()
        finally:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
                self.logger.info("Disposed the engine.")

    def __getstate__(self):
        """Allows the block to be pickleable."""
        # private attrs live in __pydantic_private__, not __dict__
        state = super().__getstate__()
        state["__pydantic_private__"] = {
            **(state["__pydantic_private__"] or {}),
            **{k: None for k in ("_engine", "_exit_stack", "_unique_results")},
        }
        return state

    def __setstate__(self, data: dict):
        """Upon loading back, restart the engine and results."""
        super().__setstate__(_upgrade_pickled_state(type(self), data))

        if self._unique_results is None:
            self._unique_results = {}

        if self._exit_stack is None:
            self._exit_stack = ExitStack()


class AsyncSqlAlchemyConnector(CredentialsBlock, DatabaseBlock):
    """
    Block used to manage authentication with a database using asynchronous drivers.

    Upon instantiating, an engine is created and maintained for the life of
    the object until the close method is called.

    It is recommended to use this block as an async context manager, which will
    automatically close the engine and its connections when the context is exited.

    It is also recommended that this block is loaded and consumed within a single task
    or flow because if the block is passed across separate tasks and flows,
    the state of the block's connection and cursor could be lost.

    Attributes:
        connection_info: SQLAlchemy URL to create the engine;
            either create from components or create from a string.
        connect_args: The options which will be passed directly to the
            DBAPI's connect() method as additional keyword arguments.
        fetch_size: The number of rows to fetch at a time.

    Example:
        Load stored database credentials and use in async context manager:
        ```python
        import asyncio
        from prefect_sqlalchemy import AsyncSqlAlchemyConnector

        async def main():
            database_block = AsyncSqlAlchemyConnector.load("BLOCK_NAME")
            async with await database_block:
                ...

        asyncio.run(main())
        ```

        Create table named customers and insert values; then fetch the first 10 rows.
        ```python
        import asyncio
        from prefect_sqlalchemy import (
            AsyncSqlAlchemyConnector, AsyncDriver, ConnectionComponents
        )

        async def main():
            async with AsyncSqlAlchemyConnector(
                connection_info=ConnectionComponents(
                    driver=AsyncDriver.SQLITE_AIOSQLITE,
                    database="prefect.db"
                )
            ) as database:
                await database.execute(
                    "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);",
                )
                for i in range(1, 42):
                    await database.execute(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        parameters={"name": "Marvin", "address": f"Highway {i}"},
                    )
                results = await database.fetch_many(
                    "SELECT * FROM customers WHERE name = :name;",
                    parameters={"name": "Marvin"},
                    size=10
                )
            print(results)

        asyncio.run(main())
        ```
    """

    _block_type_name = "Async SQLAlchemy Connector"
    _logo_url = "https://raw.githubusercontent.com/PrefectHQ/prefect/420d0d6a78bb6df1fc18bcf188fdad43c1d22ea9/assets/block-logos/sqlalchemy.png"  # type: ignore
    _documentation_url = "https://www.prefect.io/docs/integrations/prefect-sqlalchemy"  # type: ignore
    model_config = ConfigDict(arbitrary_types_allowed=True)

    connection_info: Union[ConnectionComponents, DBUrl] = Field(
        default=...,
        description=(
            "SQLAlchemy URL to create the engine; either create from components "
            "or create from a string."
        ),
    )
    connect_args: Optional[Dict[str, Any]] = Field(
        default=None,
        title="Additional Connection Arguments",
        description=(
            "The options which will be passed directly to the DBAPI's connect() "
            "method as additional keyword arguments."
        ),
    )
    fetch_size: int = Field(
        default=1, description="The number of rows to fetch at a time."
    )

    _engine: Optional[AsyncEngine] = None
    _exit_stack: Optional[AsyncExitStack] = None
    _unique_results: Optional[Dict[str, CursorResult]] = None

    def block_initialization(self) -> None:
        """
        Initializes the engine.
        """
        super().block_initialization()

        if isinstance(self.connection_info, ConnectionComponents):
            self._rendered_url = self.connection_info.create_url()
        else:
            self._rendered_url = make_url(str(self.connection_info))
        drivername = self._rendered_url.drivername

        try:
            AsyncDriver(drivername)
        except ValueError:
            raise ValueError(
                f"The driver {drivername!r} is not an async driver. "
                f"Please use `SqlAlchemyConnector` instead."
            )

        if self._unique_results is None:
            self._unique_results = {}

        if self._exit_stack is None:
            self._exit_stack = AsyncExitStack()

    def get_engine(self, **create_engine_kwargs: Any) -> AsyncEngine:
        """
        Returns an authenticated engine that can be
        used to query from databases.

        If an existing engine exists, return that one.

        Returns:
            The authenticated SQLAlchemy AsyncEngine.

        Examples:
            Create an asynchronous engine to PostgreSQL using URL params.
            ```python
            from prefect import flow
            from prefect_sqlalchemy import (
                AsyncSqlAlchemyConnector, ConnectionComponents, AsyncDriver
            )

            @flow
            async def sqlalchemy_credentials_flow():
                sqlalchemy_credentials = AsyncSqlAlchemyConnector(
                connection_info=ConnectionComponents(
                        driver=AsyncDriver.POSTGRESQL_ASYNCPG,
                        username="prefect",
                        password="prefect_password",
                        database="postgres"
                    )
                )
                print(sqlalchemy_credentials.get_engine())

            asyncio.run(sqlalchemy_credentials_flow())
            ```
        """
        if self._engine is not None:
            self.logger.debug("Reusing existing engine.")
            return self._engine

        engine_kwargs = dict(
            url=self._rendered_url,
            connect_args=self.connect_args or {},
            **create_engine_kwargs,
        )
        engine = create_async_engine(**engine_kwargs)
        self.logger.info("Created a new engine.")

        if self._engine is None:
            self._engine = engine

        return engine

    def get_connection(
        self, begin: bool = True, **connect_kwargs: Any
    ) -> AsyncConnection:
        """
        Returns a connection that can be used to query from databases.

        Args:
            begin: Whether to begin a transaction on the connection; if True, if
                any operations fail, the entire transaction will be rolled back.
            **connect_kwargs: Additional keyword arguments to pass to either
                `engine.begin` or engine.connect`.

        Returns:
            The SQLAlchemy AsyncConnection.

        Examples:
            Create an asynchronous connection as a context-managed transaction.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def main():
                sqlalchemy_connector = await AsyncSqlAlchemyConnector.load("BLOCK_NAME")
                async with sqlalchemy_connector.get_connection(begin=False) as connection:
                    await connection.execute("SELECT * FROM table LIMIT 1;")

            asyncio.run(main())
            ```
        """
        engine = self.get_engine()
        if begin:
            connection = engine.begin(**connect_kwargs)
        else:
            connection = engine.connect(**connect_kwargs)
        self.logger.info("Created a new connection.")
        return connection

    def get_client(
        self,
        client_type: Literal["engine", "connection"],
        **get_client_kwargs: Any,
    ) -> Union[AsyncEngine, AsyncConnection]:
        """
        Returns either an engine or connection that can be used to query from databases.

        Args:
            client_type: Select from either 'engine' or 'connection'.
            **get_client_kwargs: Additional keyword arguments to pass to
                either `get_engine` or `get_connection`.

        Returns:
            The authenticated SQLAlchemy engine or connection.

        Examples:
            Create an engine.
            ```python
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            sqlalchemy_connector = AsyncSqlAlchemyConnector.load("BLOCK_NAME")
            engine = sqlalchemy_connector.get_client(client_type="engine")
            ```

            Create a context managed connection.
            ```python
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            sqlalchemy_connector = AsyncSqlAlchemyConnector.load("BLOCK_NAME")
            async with sqlalchemy_connector.get_client(client_type="connection") as conn:
                ...
            ```
        """
        if client_type == "engine":
            client = self.get_engine(**get_client_kwargs)
        elif client_type == "connection":
            client = self.get_connection(**get_client_kwargs)
        else:
            raise ValueError(
                f"{client_type!r} is not supported; choose from engine or connection."
            )
        return client

    @asynccontextmanager
    async def _manage_connection(self, **get_connection_kwargs: Any):
        """Async context manager for managing connections."""
        async with self.get_connection(**get_connection_kwargs) as connection:
            yield connection

    async def _execute(
        self,
        connection: AsyncConnection,
        *execute_args: Tuple[Any],
        execute_commit: bool = True,
        **execute_kwargs: Any,
    ) -> CursorResult:
        """Execute the statement asynchronously."""
        result_set = await connection.execute(*execute_args, **execute_kwargs)
        if execute_commit:
            await connection.commit()
        return result_set

    async def _get_result_set(
        self, operation: str, *execute_args: Tuple[Any], **execute_kwargs: Any
    ) -> CursorResult:
        """
        Returns a new or existing result set.

        Args:
            operation: The SQL query or other operation to be executed.
            *execute_args: Args to pass to execute.
            **execute_kwargs: Keyword args to pass to execute.

        Returns:
            The result set from the operation.
        """
        # SQLAlchemy initializes shared type caches during execution, so hashing
        # a TextClause can produce different keys for the same query over time.
        # Keep pickle's parameter type distinctions (e.g. tuple versus list).
        input_hash = stable_hash(
            cloudpickle.dumps(((operation, *execute_args), execute_kwargs))
        )

        if input_hash not in self._unique_results.keys():
            connection = await self._exit_stack.enter_async_context(
                self.get_connection()
            )
            result_set = await self._execute(
                connection,
                text(operation),
                *execute_args,
                execute_commit=False,
                **execute_kwargs,
            )
            self._unique_results[input_hash] = result_set
        else:
            result_set = self._unique_results[input_hash]
        return result_set

    def _reset_cursor_results(self) -> None:
        """
        Closes all the existing cursor results.
        """
        input_hashes = tuple(self._unique_results.keys())
        for input_hash in input_hashes:
            try:
                cursor_result = self._unique_results.pop(input_hash)
                cursor_result.close()
            except Exception as exc:
                self.logger.warning(
                    f"Failed to close connection for input hash {input_hash!r}: {exc}"
                )

    async def reset_connections(self) -> None:
        """
        Tries to close all opened connections and their results.

        Examples:
            Resets connections so `fetch_*` methods return new results.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    results = await database.fetch_one("SELECT * FROM customers")
                    await database.reset_connections()
                    results = await database.fetch_one("SELECT * FROM customers")

            asyncio.run(example_run())
            ```
        """
        if self._exit_stack is None:
            self.logger.info("There were no connections to reset.")
            return

        self._reset_cursor_results()
        await self._exit_stack.aclose()
        self.logger.info("Reset opened connections and their results.")

    async def fetch_one(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> Tuple[Any]:
        """
        Fetch a single result from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A tuple containing the data returned by the database,
                where each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch a row repeatedly.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    await database.execute(
                        "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                    )
                    await database.execute_many(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        seq_of_parameters=[
                            {"name": "Ford", "address": "Highway 42"},
                            {"name": "Unknown", "address": "Space"},
                            {"name": "Me", "address": "Myway 88"},
                        ],
                    )
                    results = True
                    while results:
                        results = await database.fetch_one("SELECT * FROM customers")
                        print(results)

            asyncio.run(example_run())
            ```
        """
        result_set = await self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        self.logger.debug("Preparing to fetch one row.")
        row = result_set.fetchone()
        return row

    async def fetch_many(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        size: Optional[int] = None,
        **execution_options: Any,
    ) -> List[Tuple[Any]]:
        """
        Fetch a limited number of results from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            size: The number of results to return; if None or 0, uses the value of
                `fetch_size` configured on the block.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A list of tuples containing the data returned by the database,
                where each row is a tuple and each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch two rows repeatedly.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    await database.execute(
                        "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                    )
                    await database.execute_many(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        seq_of_parameters=[
                            {"name": "Ford", "address": "Highway 42"},
                            {"name": "Unknown", "address": "Space"},
                            {"name": "Me", "address": "Myway 88"},
                        ],
                    )
                    results = await database.fetch_many("SELECT * FROM customers", size=2)
                    print(results)
                    results = await database.fetch_many("SELECT * FROM customers", size=2)
                    print(results)

            asyncio.run(example_run())
            ```
        """
        result_set = await self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        size = size or self.fetch_size
        self.logger.debug(f"Preparing to fetch {size} rows.")
        rows = result_set.fetchmany(size=size)
        return rows

    async def fetch_all(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> List[Tuple[Any]]:
        """
        Fetch all results from the database.

        Repeated calls using the same inputs to *any* of the fetch methods of this
        block will skip executing the operation again, and instead,
        return the next set of results from the previous execution,
        until the reset_connections method is called.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Returns:
            A list of tuples containing the data returned by the database,
                where each row is a tuple and each column is a value in the tuple.

        Examples:
            Create a table, insert three rows into it, and fetch all where name is 'Me'.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    await database.execute(
                        "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                    )
                    await database.execute_many(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        seq_of_parameters=[
                            {"name": "Ford", "address": "Highway 42"},
                            {"name": "Unknown", "address": "Space"},
                            {"name": "Me", "address": "Myway 88"},
                        ],
                    )
                    results = await database.fetch_all(
                        "SELECT * FROM customers WHERE name = :name",
                        parameters={"name": "Me"}
                    )

            asyncio.run(example_run())
            ```
        """
        result_set = await self._get_result_set(
            operation, parameters, execution_options=execution_options
        )
        self.logger.debug("Preparing to fetch all rows.")
        rows = result_set.fetchall()
        return rows

    async def execute(
        self,
        operation: str,
        parameters: Optional[Dict[str, Any]] = None,
        **execution_options: Any,
    ) -> CursorResult:
        """
        Executes an operation on the database.
        This method is intended to be used for operations that do not return data,
        such as INSERT, UPDATE, or DELETE.

        Unlike the fetch methods, this method will always execute the operation
        upon calling.

        Args:
            operation: The SQL query or other operation to be executed.
            parameters: The parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Examples:
            Create a table and insert one row into it.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    await database.execute(
                        "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                    )
                    await database.execute(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        parameters={"name": "Marvin", "address": "Highway 42"},
                    )

            asyncio.run(example_run())
            ```
        """
        async with self._manage_connection(begin=False) as connection:
            result = await self._execute(
                connection,
                text(operation),
                parameters,
                execution_options=execution_options,
            )
        self.logger.info(f"Executed the operation, {operation!r}")
        return result

    async def execute_many(
        self,
        operation: str,
        seq_of_parameters: List[Dict[str, Any]],
        **execution_options: Any,
    ) -> CursorResult:
        """
        Executes many operations on the database.
        This method is intended to be used for operations that do not return data,
        such as INSERT, UPDATE, or DELETE.

        Unlike the fetch methods, this method will always execute the operation
        upon calling.

        Args:
            operation: The SQL query or other operation to be executed.
            seq_of_parameters: The sequence of parameters for the operation.
            **execution_options: Options to pass to `Connection.execution_options`.

        Examples:
            Create a table and insert two rows into it.
            ```python
            import asyncio
            from prefect_sqlalchemy import AsyncSqlAlchemyConnector

            async def example_run():
                async with AsyncSqlAlchemyConnector.load("MY_BLOCK") as database:
                    await database.execute(
                        "CREATE TABLE IF NOT EXISTS customers (name varchar, address varchar);"
                    )
                    await database.execute_many(
                        "INSERT INTO customers (name, address) VALUES (:name, :address);",
                        seq_of_parameters=[
                            {"name": "Ford", "address": "Highway 42"},
                            {"name": "Unknown", "address": "Space"},
                            {"name": "Me", "address": "Myway 88"},
                        ],
                    )

            asyncio.run(example_run())
            ```
        """
        async with self._manage_connection(begin=False) as connection:
            result = await self._execute(
                connection,
                text(operation),
                seq_of_parameters,
                execution_options=execution_options,
            )
        self.logger.info(
            f"Executed {len(seq_of_parameters)} operations based off {operation!r}."
        )
        return result

    async def __aenter__(self):
        """
        Start an asynchronous database engine upon entry.
        """
        return self

    async def __aexit__(self, *args):
        """
        Dispose the asynchronous database engine upon exit.
        """
        await self.close()

    async def close(self) -> None:
        """
        Closes async connections and its cursors.
        """
        try:
            await self.reset_connections()
        finally:
            if self._engine is not None:
                await self._engine.dispose()
                self._engine = None
                self.logger.info("Disposed the engine.")

    def __getstate__(self):
        """Allows the block to be pickleable."""
        # private attrs live in __pydantic_private__, not __dict__
        state = super().__getstate__()
        state["__pydantic_private__"] = {
            **(state["__pydantic_private__"] or {}),
            **{k: None for k in ("_engine", "_exit_stack", "_unique_results")},
        }
        return state

    def __setstate__(self, data: dict):
        """Upon loading back, restart the engine and results."""
        super().__setstate__(_upgrade_pickled_state(type(self), data))

        if self._unique_results is None:
            self._unique_results = {}

        if self._exit_stack is None:
            self._exit_stack = AsyncExitStack()
