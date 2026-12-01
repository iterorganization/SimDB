import contextlib
import json
import operator
import shutil
import sys
import uuid
from datetime import datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional, Tuple, cast

import appdirs
import sqlalchemy.orm
from alembic.config import Config as AlembicConfig
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from rich.prompt import Confirm
from sqlalchemy import (
    Float,
    String,
    Text,
    case,
    create_engine,
    false,
    func,
    text,
    true,
)
from sqlalchemy import and_ as sql_and
from sqlalchemy import cast as sql_cast
from sqlalchemy import or_ as sql_or
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.sql import elements

from simdb.config import Config
from simdb.enums import IngestionStatus
from simdb.json import CustomDecoder, CustomEncoder
from simdb.query import QueryType
from simdb.remote.models import SimulationReference

from .models import Base
from .models.file import File
from .models.simulation import Simulation
from .online_migrations import run_online_migrations

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class DatabaseError(RuntimeError):
    pass


class DatabaseUninitializedError(DatabaseError):
    pass


class DatabaseOutdatedError(DatabaseError):
    pass


class DatabaseTooNewError(DatabaseError):
    pass


class SimulationIngestionInProgressError(DatabaseError):
    pass


class WatcherExistsError(DatabaseError):
    pass


def _alembic_config() -> AlembicConfig:
    """Build an Alembic config pointing at the migrations shipped with this package.

    The migration scripts live inside the ``simdb`` package
    """
    config = AlembicConfig()
    config.set_main_option("script_location", str(_MIGRATIONS_DIR))
    return config


def check_migrations(engine) -> str:
    """Check that the database is up-to-date with the latest Alembic migration.

    Raises :class:`DatabaseUninitializedError` if the database has not been
    initialised at all (i.e. the ``alembic_version`` table is absent), or
    :class:`DatabaseOutdatedError` if the database schema is behind the head
    revision, or :class:`DatabaseTooNewError` if the database is at a revision
    this version of SimDB does not know (i.e. it was migrated by a newer SimDB).
    """
    script = ScriptDirectory.from_config(_alembic_config())
    head_revision = script.get_current_head()

    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        current_revision = context.get_current_revision()

    if current_revision is None:
        raise DatabaseUninitializedError(
            "The database has not been initialised. "
            f"Run 'DATABASE_URL={engine.url} alembic upgrade head' before starting the "
            "server. "
        )

    known_revisions = {rev.revision for rev in script.walk_revisions()}
    if current_revision not in known_revisions:
        raise DatabaseTooNewError(
            f"Database is at revision {current_revision}, which this version of "
            "SimDB does not know: it was migrated by a newer version of SimDB. "
            "Upgrade SimDB to use this database."
        )

    if current_revision != head_revision:
        raise DatabaseOutdatedError(
            f"Database schema is out of date: current revision is {current_revision}, "
            f"but the latest revision is {head_revision}. "
            f"Run 'DATABASE_URL={engine.url} alembic upgrade head' to apply pending "
            "migrations. "
        )
    return current_revision


def run_migrations(engine) -> None:
    """Run the database migrations."""
    script = ScriptDirectory.from_config(_alembic_config())

    def upgrade(rev, context):
        return script._upgrade_revs("head", rev)

    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"target_metadata": Base.metadata, "fn": upgrade}
        )

        with context.begin_transaction(), Operations.context(context):
            context.run_migrations()


TYPING = TYPE_CHECKING or "sphinx" in sys.modules

if TYPING:
    # Only importing these for type checking and documentation generation in order to
    # speed up runtime startup.
    import sqlalchemy
    from sqlalchemy.orm import scoped_session

    from simdb.query import QueryType

    from .models import Base
    from .models.file import File
    from .models.simulation import Simulation
    from .models.watcher import Watcher

    class Session(scoped_session):
        def query(self, obj: Base, *args, **kwargs) -> Any:
            pass

        def commit(self):
            pass

        def delete(self, obj: Base):
            pass

        def add(self, obj: Base, *args, **kwargs):
            pass

        def rollback(self):
            pass

        def execute(self, query: Any, *args, **kwargs) -> Any:
            pass


def _is_hex_string(string: str) -> bool:
    try:
        int(string, 16)
        return True
    except ValueError:
        return False


class Database:
    """
    Class to wrap the database access.
    """

    engine: "sqlalchemy.engine.Engine"
    _session: Optional["sqlalchemy.orm.scoped_session"] = None

    class DBMS(Enum):
        """
        DBMSs supported.
        """

        SQLITE = auto()
        POSTGRESQL = auto()
        MSSQL = auto()

    def __init__(self, db_type: DBMS, scopefunc=None, **kwargs) -> None:
        """
        Create a new Database object.

        :param db_type: The DBMS to use.
        :param kwargs: DBMS specific keyword args:
            SQLITE:
                file: the sqlite database file path
            POSTGRESQL:
                host:       the host to connect to
                port:       the port to connect to
                user:       the user to connect as [optional, defaults to simdb]
                password:   the password for the user [optional, defaults to simdb]
                db_name:    the database name [optional, defaults to simdb]
        """
        if db_type == Database.DBMS.SQLITE:
            if "file" not in kwargs:
                raise ValueError("Missing file parameter for SQLITE database")

            self.engine: sqlalchemy.engine.Engine = create_engine(
                "sqlite:///{file}".format(**kwargs),
                json_serializer=lambda obj: json.dumps(obj, cls=CustomEncoder),
                json_deserializer=lambda s: json.loads(s, cls=CustomDecoder),
            )

        elif db_type == Database.DBMS.POSTGRESQL:
            if "host" not in kwargs:
                raise ValueError("Missing host parameter for POSTGRESQL database")
            if "port" not in kwargs:
                raise ValueError("Missing port parameter for POSTGRESQL database")
            kwargs.setdefault("user", "simdb")
            kwargs.setdefault("password", "simdb")
            kwargs.setdefault("db_name", "simdb")

            self.engine: sqlalchemy.engine.Engine = create_engine(
                "postgresql+psycopg2://{user}:{password}@{host}:{port}/{db_name}".format(
                    **kwargs
                ),
                pool_size=25,
                max_overflow=50,
                pool_pre_ping=True,
                pool_recycle=3600,
                json_serializer=lambda obj: json.dumps(obj, cls=CustomEncoder),
                json_deserializer=lambda s: json.loads(s, cls=CustomDecoder),
            )
        elif db_type == Database.DBMS.MSSQL:
            if "user" not in kwargs:
                raise ValueError("Missing user parameter for MSSQL database")
            if "password" not in kwargs:
                raise ValueError("Missing password parameter for MSSQL database")
            if "dsnname" not in kwargs:
                raise ValueError("Missing dsnname parameter for MSSQL database")
            self.engine: sqlalchemy.engine.Engine = create_engine(
                "mssql+pyodbc://{user}:{password}@{dsnname}".format(**kwargs)
            )
        else:
            raise ValueError("Unknown database type: " + db_type.name)
        Base.metadata.bind = self.engine
        if scopefunc is None:

            def scopefunc():
                return 0

        self.session: Session = cast(
            "Session",
            scoped_session(sessionmaker(bind=self.engine), scopefunc=scopefunc),
        )

    def close(self):
        """Close the database session and dispose of the engine."""
        if hasattr(self, "session"):
            self.session.remove()  # For scoped_session
        if hasattr(self, "engine"):
            self.engine.dispose()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _get_simulation_data(
        self, query, meta_keys, limit, page, sort_by="", sort_asc=False
    ) -> Tuple[int, List]:
        """
        Build simulation data from query results with JSON metadata.

        :param query: SQLAlchemy query object
        :param meta_keys: List of metadata keys to include
        :param limit: Maximum number of results per page
        :param page: Page number (1-indexed)
        :param sort_by: Field name to sort by (can be alias/uuid/datetime/metadata key)
        :param sort_asc: Sort in ascending order if True, descending if False
        :return: Tuple of (total_count, list of simulation dicts)
        """
        total_count = query.count()

        # PostgreSQL does not guarantee row order without ORDER BY; see
        # https://www.postgresql.org/docs/current/queries-order.html.
        # Always apply_sort_by to avoid unreliable listings and
        # artefacts like duplications in pagination, etc.
        query = self._apply_sort_by(query, sort_by, sort_asc)

        if limit:
            offset = (page - 1) * limit
            query = query.limit(limit).offset(offset)

        all_rows = query.all()

        results = []
        for row in all_rows:
            sim_data = {
                "alias": row.alias,
                "uuid": row.uuid,
                "datetime": row.datetime.isoformat(),
            }

            meta_dict = row._metadata or {}

            sim_data["_meta_dict"] = meta_dict

            if meta_keys:
                sim_data["metadata"] = [
                    {"element": k, "value": v}
                    for k, v in meta_dict.items()
                    if k in meta_keys
                ]

            results.append(sim_data)

        for sim_data in results:
            sim_data.pop("_meta_dict", None)

        return total_count, results

    def _apply_sort_by(self, query, sort_by: str = "", sort_asc: bool = False):
        """
        Apply ORDER BY clause to query for given sort field.

        :param query: SQLAlchemy query object
        :param sort_by: Field name to sort by, defaults to "uuid"
        :param sort_asc: Sort in ascending order if True, descending if False
        :return: Query with ORDER BY applied
        """
        dialect = self.engine.dialect.name

        # Default to uuid, the only required and unique column,
        # so listings stay stable.
        if not sort_by:
            sort_by = "uuid"

        if sort_by == "alias":
            return query.order_by(
                Simulation.alias if sort_asc else Simulation.alias.desc(),
                Simulation.uuid if sort_asc else Simulation.uuid.desc(),
            )
        elif sort_by == "uuid":
            return query.order_by(
                Simulation.uuid if sort_asc else Simulation.uuid.desc()
            )
        elif sort_by == "datetime":
            # However unlikely, datetime is not unique; add uuid for reproducible order.
            return query.order_by(
                Simulation.datetime if sort_asc else Simulation.datetime.desc(),
                Simulation.uuid if sort_asc else Simulation.uuid.desc(),
            )
        else:
            sort_col = self._get_json_sort_column(sort_by, dialect)
            if sort_col is not None:
                return query.order_by(
                    sort_col if sort_asc else sort_col.desc(),
                    Simulation.uuid if sort_asc else Simulation.uuid.desc(),
                )
        # Could not sort.
        raise DatabaseError(f"Unknown sort column: {sort_by}")

    def _get_json_sort_column(self, key: str, dialect: str):
        """
        Get SQLAlchemy column expression for sorting by JSON metadata key.

        :param key: Metadata key to sort by
        :param dialect: Database dialect name
        :return: Column expression for ORDER BY
        """
        sort_exprs = {
            "postgresql": Simulation._metadata.op("->>")(key),
            "sqlite": func.json_extract(Simulation._metadata, f'$."{key}"'),
        }
        return sort_exprs.get(dialect)

    def _find_simulation(self, sim_ref: str) -> "Simulation":
        try:
            sim_uuid = uuid.UUID(sim_ref)
            simulation = (
                self.session.query(Simulation).filter_by(uuid=sim_uuid).one_or_none()
            )
        except ValueError:
            try:
                simulation = (
                    self.session.query(Simulation)
                    .filter(
                        sql_or(
                            sql_cast(Simulation.uuid, Text).startswith(sim_ref),
                            Simulation.alias == sim_ref,
                        )
                    )
                    .one_or_none()
                )
            except SQLAlchemyError:
                simulation = None
        if not simulation:
            raise DatabaseError(f"Simulation {sim_ref} not found.") from None
        return simulation

    def remove(self):
        """
        Remove the current session
        """
        if self.session:
            self.session.remove()

    def reset(self) -> None:
        """
        Clear all the data out of the database.

        :return: None
        """

        with contextlib.closing(self.engine.connect()) as con:
            trans = con.begin()
            for table in reversed(Base.metadata.sorted_tables):
                con.execute(table.delete())
            trans.commit()

    def list_simulations(
        self, meta_keys: Optional[List[str]] = None, limit: int = 0
    ) -> List["Simulation"]:
        """
        Return a list of all the simulations stored in the database.

        :return: A list of Simulations.
        """
        query = self.session.query(Simulation)
        if limit:
            query = query.limit(limit)
        return query.all()

    def list_simulation_data(
        self,
        meta_keys: Optional[List[str]] = None,
        limit: int = 0,
        page: int = 1,
        sort_by: str = "",
        sort_asc: bool = False,
    ) -> Tuple[int, List[dict]]:
        """
        Return a list of all the simulations stored in the database.

        :return: A tuple of (total_count, list of simulation data dicts).
        """
        query = self.session.query(Simulation)

        return self._get_simulation_data(
            query, meta_keys, limit, page, sort_by, sort_asc
        )

    def get_simulation_data(self, query):
        limit_query = query
        return limit_query

    def list_files(self) -> List["File"]:
        """
        Return a list of all the files stored in the database.

        :return:  A list of Files.
        """

        return self.session.query(File).all()

    def delete_simulation(self, sim_ref: str, force: bool = False) -> "Simulation":
        """
        Delete the specified simulation from the database.

        :param sim_ref: The simulation UUID or alias.
        :param force: When True, delete even if ingestion is still in a
            non-terminal state. This is an escape hatch for simulations left
            stuck (e.g. the broker was down at enqueue time or a worker died
            mid-ingestion) and would otherwise be undeletable.
        :return: None
        """
        simulation = self._find_simulation(sim_ref)
        if (
            not force
            and simulation.ingestion_status
            and not simulation.ingestion_status.is_terminal()
        ):
            raise SimulationIngestionInProgressError(
                f"Simulation {sim_ref} is still being ingested "
                f"(status {simulation.ingestion_status.value}); "
                f"retry once ingestion has finished"
            )
        for file in simulation.inputs:
            self.session.delete(file)
        for file in simulation.outputs:
            self.session.delete(file)
        self.session.delete(simulation)
        self.session.commit()
        return simulation

    def fail_stale_ingestions(self, older_than: timedelta) -> int:
        """Mark simulations stuck in a non-terminal ingestion state as failed.

        A simulation is considered stale when its ingestion status is
        non-terminal and it has not been updated for longer than *older_than*.
        This recovers simulations left stuck by an event that never produced a
        status transition (e.g. a hard-killed worker), keeping them deletable.

        :param older_than: How long a simulation must have been stuck before it
            is failed.
        :return: The number of simulations that were marked as failed.
        """
        cutoff = datetime.now() - older_than
        non_terminal = [
            status for status in IngestionStatus if not status.is_terminal()
        ]
        stale = (
            self.session.query(Simulation)
            .filter(Simulation.ingestion_status.in_(non_terminal))
            .filter(Simulation.ingestion_status_updated_at < cutoff)
            .all()
        )
        for simulation in stale:
            simulation.ingestion_status = IngestionStatus.COPY_FAILED
        if stale:
            self.session.commit()
        return len(stale)

    def _build_json_filter(
        self,
        column: Any,
        key: str,
        query_type: "QueryType",
        compare_value: str,
    ) -> Optional[elements.BinaryExpression]:
        dialect = self.engine.dialect.name

        if dialect == "postgresql":
            json_obj = column.op("->")(key)
            json_access = column.op("->>")(key)
            json_min = column.op("->")(key).op("->>")("min")
            json_max = column.op("->")(key).op("->>")("max")
        elif dialect == "sqlite":
            json_obj = func.json_extract(column, f'$."{key}"')
            json_access = func.json_extract(column, f'$."{key}"')
            json_min = func.json_extract(column, f'$."{key}".min')
            json_max = func.json_extract(column, f'$."{key}".max')
        else:
            return None

        try:
            cmp_float = float(compare_value)
        except ValueError:
            cmp_float = None

        def _string_cmp(op):
            if dialect == "postgresql":
                return op(json_access, compare_value)
            return op(func.cast(json_access, String), compare_value)

        def _is_number():
            if dialect == "postgresql":
                return func.jsonb_typeof(json_obj) == "number"
            return func.json_type(column, f'$."{key}"').in_(["integer", "real"])

        def _is_range():
            if dialect == "postgresql":
                return sql_and(
                    func.jsonb_typeof(json_obj) == "object",
                    func.jsonb_typeof(json_obj.op("->")("min")) == "number",
                    func.jsonb_typeof(json_obj.op("->")("max")) == "number",
                )
            numeric = ["integer", "real"]
            return sql_and(
                func.json_type(column, f'$."{key}"') == "object",
                func.json_type(column, f'$."{key}".min').in_(numeric),
                func.json_type(column, f'$."{key}".max').in_(numeric),
            )

        def _is_string():
            if dialect == "postgresql":
                return func.jsonb_typeof(json_obj) == "string"
            return func.json_type(column, f'$."{key}"') == "text"

        def _number_cmp(cmp_op):
            return sql_and(_is_number(), cmp_op())

        def _num_with_op(cmp_op):
            if cmp_float is None:
                return None
            return _number_cmp(cmp_op)

        def _range_cmp(cmp_op, otherwise=None):
            if cmp_float is None:
                return None
            is_range = _is_range()
            low = sql_cast(json_min, Float)
            high = sql_cast(json_max, Float)
            if otherwise is None:
                otherwise = false()
            return case((is_range, cmp_op(low, high)), else_=otherwise)

        def _scalar_or_range(scalar, range_):
            if scalar is None:
                return range_
            if range_ is None:
                return scalar
            return sql_or(scalar, range_)

        ordering_ops = {
            QueryType.GT: operator.gt,
            QueryType.GE: operator.ge,
            QueryType.LT: operator.lt,
            QueryType.LE: operator.le,
            QueryType.AGT: operator.gt,
            QueryType.AGE: operator.ge,
            QueryType.ALT: operator.lt,
            QueryType.ALE: operator.le,
        }
        if cmp_float is None and query_type in ordering_ops:
            # Non-numeric VALUE: compare strings alphabetically, never numbers.
            op = ordering_ops[query_type]
            return case(
                (_is_string(), _string_cmp(lambda a, b: op(func.lower(a), b.lower()))),
                else_=false(),
            )

        # On a {min, max} range: eq/in = inside, ne/ni = outside, gt/lt = whole range.
        if query_type == QueryType.EQ:
            return _scalar_or_range(
                _string_cmp(lambda a, b: func.lower(a) == b.lower()),
                # Every value in the range equals VALUE: same as ge + le.
                _range_cmp(lambda lo, hi: sql_and(lo >= cmp_float, hi <= cmp_float)),
            )
        elif query_type == QueryType.NE:
            scalar_ne = _string_cmp(lambda a, b: func.lower(a) != b.lower())
            range_ne = _range_cmp(
                # Opposite of eq: some value in the range differs from VALUE.
                lambda lo, hi: sql_or(lo < cmp_float, hi > cmp_float),
                otherwise=scalar_ne,
            )
            return scalar_ne if range_ne is None else range_ne
        elif query_type in (QueryType.IN, QueryType.NI):
            # Numbers/ranges: min <= VALUE <= max (no substring); text: substring.
            negate = query_type == QueryType.NI
            if negate:
                text_cmp = _string_cmp(lambda a, b: a.notilike(f"%{b}%"))
            else:
                text_cmp = _string_cmp(lambda a, b: a.ilike(f"%{b}%"))
            if cmp_float is None:
                return case(
                    (sql_or(_is_range(), _is_number()), true() if negate else false()),
                    else_=text_cmp,
                )
            if negate:
                range_match = sql_or(
                    sql_cast(json_min, Float) > cmp_float,
                    sql_cast(json_max, Float) < cmp_float,
                )
                number_match = sql_cast(json_access, Float) != cmp_float
            else:
                range_match = sql_and(
                    sql_cast(json_min, Float) <= cmp_float,
                    sql_cast(json_max, Float) >= cmp_float,
                )
                number_match = sql_cast(json_access, Float) == cmp_float
            return case(
                (_is_range(), range_match),
                (_is_number(), number_match),
                else_=text_cmp,
            )
        elif query_type == QueryType.GT:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) > cmp_float),
                _range_cmp(lambda lo, hi: lo > cmp_float),
            )
        elif query_type == QueryType.GE:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) >= cmp_float),
                _range_cmp(lambda lo, hi: lo >= cmp_float),
            )
        elif query_type == QueryType.LT:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) < cmp_float),
                _range_cmp(lambda lo, hi: hi < cmp_float),
            )
        elif query_type == QueryType.LE:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) <= cmp_float),
                _range_cmp(lambda lo, hi: hi <= cmp_float),
            )
        # agt/age/alt/ale: any value satisfies it; on a scalar same as gt/ge/lt/le.
        elif query_type == QueryType.AGT:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) > cmp_float),
                _range_cmp(lambda lo, hi: hi > cmp_float),
            )
        elif query_type == QueryType.AGE:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) >= cmp_float),
                _range_cmp(lambda lo, hi: hi >= cmp_float),
            )
        elif query_type == QueryType.ALT:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) < cmp_float),
                _range_cmp(lambda lo, hi: lo < cmp_float),
            )
        elif query_type == QueryType.ALE:
            return _scalar_or_range(
                _num_with_op(lambda: sql_cast(json_access, Float) <= cmp_float),
                _range_cmp(lambda lo, hi: lo <= cmp_float),
            )

        return None

    def _build_json_query(self, constraints: List[Tuple[str, str, "QueryType"]]) -> Any:
        if not constraints:
            return self.session.query(Simulation)

        query = self.session.query(Simulation)

        for name, value, query_type in constraints:
            if name == "alias":
                v = value
                alias_filters = {
                    QueryType.EQ: lambda v=v: func.lower(Simulation.alias) == v.lower(),
                    QueryType.IN: lambda v=v: Simulation.alias.ilike(f"%{v}%"),
                    QueryType.NI: lambda v=v: Simulation.alias.notilike(f"%{v}%"),
                    QueryType.NE: lambda v=v: func.lower(Simulation.alias) != v.lower(),
                    QueryType.EXIST: lambda: Simulation.alias.isnot(None),
                }
                filter_fn = alias_filters.get(query_type)
                if filter_fn:
                    query = query.filter(filter_fn())
            elif name == "uuid":
                v = value
                uuid_filters = {
                    QueryType.EQ: lambda v=v: Simulation.uuid == uuid.UUID(v),
                    QueryType.IN: lambda v=v: func.REPLACE(
                        sql_cast(Simulation.uuid, String), "-", ""
                    ).ilike(f"%{v.replace('-', '')}%"),
                    QueryType.NI: lambda v=v: func.REPLACE(
                        sql_cast(Simulation.uuid, String), "-", ""
                    ).notilike(f"%{v.replace('-', '')}%"),
                    QueryType.NE: lambda v=v: Simulation.uuid != uuid.UUID(v),
                    QueryType.EXIST: lambda: Simulation.uuid.isnot(None),
                }
                filter_fn = uuid_filters.get(query_type)
                if filter_fn:
                    query = query.filter(filter_fn())
            elif name == "creation_date":
                date_time = datetime.strptime(
                    value.replace("_", ":"), "%Y-%m-%d %H:%M:%S"
                )
                dt_filters = {
                    QueryType.EQ: Simulation.datetime == date_time,
                    QueryType.GT: Simulation.datetime > date_time,
                    QueryType.GE: Simulation.datetime >= date_time,
                    QueryType.LT: Simulation.datetime < date_time,
                    QueryType.LE: Simulation.datetime <= date_time,
                    QueryType.NE: Simulation.datetime != date_time,
                    QueryType.EXIST: Simulation.datetime.isnot(None),
                }
                filter_expr = dt_filters.get(query_type)
                if filter_expr:
                    query = query.filter(filter_expr)
            else:
                if query_type == QueryType.EXIST:
                    dialect = self.engine.dialect.name
                    if dialect == "sqlite":
                        exist_filter = func.json_extract(
                            Simulation._metadata, f'$."{name}"'
                        ).isnot(None)
                    else:
                        exist_filter = Simulation._metadata.op("->>")(name).isnot(None)
                    query = query.filter(exist_filter)
                else:
                    meta_filter = self._build_json_filter(
                        Simulation._metadata,
                        name,
                        query_type,
                        value,
                    )
                    if meta_filter is not None:
                        query = query.filter(meta_filter)

        return query

    def query_meta(
        self, constraints: List[Tuple[str, str, "QueryType"]]
    ) -> List["Simulation"]:
        """
        Query the metadata and return matching simulations.

        :return:
        """
        query = self._build_json_query(constraints)
        result = query.all()
        return result

    def query_meta_data(
        self,
        constraints: List[Tuple[str, str, "QueryType"]],
        meta_keys: List[str],
        limit: int = 0,
        page: int = 1,
        sort_by: str = "",
        sort_asc: bool = False,
    ) -> Tuple[int, List[dict]]:
        """
        Query the metadata and return matching simulations.

        :return:
        """
        query = self._build_json_query(constraints)
        result = self._get_simulation_data(
            query, meta_keys, limit, page, sort_by, sort_asc
        )
        return result

    def get_simulation(self, sim_ref: str) -> "Simulation":
        """
        Get the specified simulation from the database.

        :param sim_ref: The simulation UUID or alias.
        :return: The Simulation.
        """
        simulation = self._find_simulation(sim_ref)
        return simulation

    def get_simulation_parents(self, simulation: "Simulation") -> List[dict]:
        subquery = (
            self.session.query(File.checksum)
            .filter(File.checksum != "")
            .filter(File.input_for.contains(simulation))
            .subquery()
        )
        query = (
            self.session.query(Simulation.uuid, Simulation.alias)
            .join(Simulation.outputs)
            .filter(File.checksum.in_(subquery.select()))
            .filter(Simulation.alias != simulation.alias)
            .distinct()
        )
        return [{"uuid": r.uuid, "alias": r.alias} for r in query.all()]

    def get_simulation_parents_ref(
        self, simulation: "Simulation"
    ) -> List[SimulationReference]:
        subquery = (
            self.session.query(File.checksum)
            .filter(File.checksum != "")
            .filter(File.input_for.contains(simulation))
            .subquery()
        )
        query = (
            self.session.query(Simulation.uuid, Simulation.alias)
            .join(Simulation.outputs)
            .filter(File.checksum.in_(subquery.select()))
            .filter(Simulation.alias != simulation.alias)
            .distinct()
        )
        return [SimulationReference(uuid=r.uuid, alias=r.alias) for r in query.all()]

    def get_simulation_children(self, simulation: "Simulation") -> List[dict]:
        subquery = (
            self.session.query(File.checksum)
            .filter(File.checksum != "")
            .filter(File.output_of.contains(simulation))
            .subquery()
        )
        query = (
            self.session.query(Simulation.uuid, Simulation.alias)
            .join(Simulation.inputs)
            .filter(File.checksum.in_(subquery.select()))
            .filter(Simulation.alias != simulation.alias)
            .distinct()
        )
        return [{"uuid": r.uuid, "alias": r.alias} for r in query.all()]

    def get_simulation_children_ref(
        self, simulation: "Simulation"
    ) -> List[SimulationReference]:
        subquery = (
            self.session.query(File.checksum)
            .filter(File.checksum != "")
            .filter(File.output_of.contains(simulation))
            .subquery()
        )
        query = (
            self.session.query(Simulation.uuid, Simulation.alias)
            .join(Simulation.inputs)
            .filter(File.checksum.in_(subquery.select()))
            .filter(Simulation.alias != simulation.alias)
            .distinct()
        )
        return [SimulationReference(uuid=r.uuid, alias=r.alias) for r in query.all()]

    def get_file(self, file_uuid_str: str) -> "File":
        """
        Get the specified file from the database.

        :param file_uuid_str: The string representation of the file UUID.
        :return: The File.
        """

        try:
            file_uuid = uuid.UUID(file_uuid_str)
            file = self.session.query(File).filter_by(uuid=file_uuid).one_or_none()
        except ValueError as err:
            raise DatabaseError(f"Invalid UUID {file_uuid_str}.") from err
        if file is None:
            raise DatabaseError(f"Failed to find file {file_uuid.hex}.")
        self.session.commit()
        return file

    def get_metadata(self, sim_ref: str, name: str) -> List[str]:
        """
        Get all the metadata for the given simulation with the given key.

        :param sim_ref: the simulation identifier
        :param name: the metadata key
        :return: The matching metadata values.
        """
        simulation = self._find_simulation(sim_ref)
        self.session.commit()
        return simulation.find_meta(name)

    def add_watcher(self, sim_ref: str, watcher: "Watcher") -> "Simulation":
        sim = self._find_simulation(sim_ref)
        for existing in sim.watchers:
            if (
                existing.username == watcher.username
                or existing.email.lower() == watcher.email.lower()
            ):
                raise WatcherExistsError(
                    f"{existing.username} ({existing.email}) is already watching "
                    f"simulation {sim_ref}. Remove the watcher first to change it."
                )
        sim.watchers.append(watcher)
        self.session.commit()
        return sim

    def remove_watcher(self, sim_ref: str, username: str) -> "Simulation":
        sim = self._find_simulation(sim_ref)
        watchers = [w for w in sim.watchers if w.username == username]
        if not watchers:
            raise DatabaseError(f"Watcher not found for simulation {sim_ref}.")
        for watcher in watchers:
            sim.watchers.remove(watcher)
        self.session.commit()
        return sim

    def list_watchers(self, sim_ref: str) -> List["Watcher"]:
        return self._find_simulation(sim_ref).watchers

    def list_metadata_keys(self) -> List[dict]:
        dialect = self.engine.dialect.name
        if dialect == "postgresql":
            result = self.session.execute(
                text("""
                    SELECT DISTINCT j.key,
                           CASE
                             WHEN j.value ? 'min' AND j.value ? 'max' THEN 'Range'
                             ELSE jsonb_typeof(j.value)::text
                           END as value_type
                    FROM simulations, jsonb_each(metadata) AS j
                """)
            ).fetchall()
            return [{"name": row[0], "type": row[1]} for row in result]
        else:
            result = self.session.execute(
                text("""
                    SELECT DISTINCT j.key, j.value
                    FROM simulations, json_each(simulations.metadata) AS j
                """)
            ).fetchall()
            type_map = {}
            for row in result:
                key, value = row
                if value in ("null", None):
                    continue
                try:
                    parsed = json.loads(value) if isinstance(value, str) else value
                    if isinstance(parsed, dict) and "min" in parsed and "max" in parsed:
                        type_map[key] = "Range"
                    elif isinstance(parsed, dict):
                        type_map[key] = "Object"
                    else:
                        type_map[key] = type(parsed).__name__
                except (json.JSONDecodeError, TypeError):
                    type_map[key] = "String"
            return [{"name": k, "type": v} for k, v in type_map.items()]

    def list_metadata_values(self, name: str) -> List[str]:
        if name == "alias":
            query = self.session.query(Simulation.alias).filter(
                Simulation.alias.isnot(None)
            )
            data = [row[0] for row in query.all()]
        else:
            dialect = self.engine.dialect.name
            if dialect == "postgresql":
                result = self.session.execute(
                    text("""
                        SELECT DISTINCT j.value
                        FROM simulations, jsonb_each_text(metadata) AS j
                        WHERE j.key = :key AND j.value IS NOT NULL
                    """),
                    {"key": name},
                ).fetchall()
                data = [row[0] for row in result]
            else:
                result = self.session.execute(
                    text("""
                        SELECT DISTINCT j.value
                        FROM simulations, json_each(simulations.metadata) AS j
                        WHERE j.key = :key AND j.value IS NOT NULL
                    """),
                    {"key": name},
                ).fetchall()
                data = []
                for row in result:
                    try:
                        parsed = (
                            json.loads(row[0]) if isinstance(row[0], str) else row[0]
                        )
                        data.append(parsed)
                    except (json.JSONDecodeError, TypeError):
                        data.append(row[0])

        try:
            return sorted(data)
        except TypeError:
            return data

    def insert_simulation(self, simulation: "Simulation") -> None:
        """
        Insert the given simulation into the database.

        :param simulation: The Simulation to insert.
        :return: None
        """

        try:
            self.session.add(simulation)
            self.session.commit()
        except IntegrityError as err:
            self.session.rollback()
            if "alias" in str(err.orig):
                raise DatabaseError(
                    f"Simulation already exists with alias {simulation.alias} - please "
                    "use a unique alias."
                ) from err
            elif "uuid" in str(err.orig):
                raise DatabaseError(
                    f"Simulation already exists with uuid {simulation.uuid}."
                ) from err
            raise DatabaseError(str(err.orig)) from err
        except DBAPIError as err:
            self.session.rollback()
            raise DatabaseError(str(err.orig)) from err

    def get_aliases(self, prefix: Optional[str]) -> List[str]:
        if prefix:
            query = self.session.query(Simulation.alias).filter(
                Simulation.alias.ilike(prefix + "%")
            )
            return [alias for (alias,) in query.all()]
        else:
            query = self.session.query(Simulation.alias)
            return [alias for (alias,) in query.all()]


def get_local_db(config: Config) -> Database:
    db_file = Path(
        config.get_string_option("db.file", default=None)
        or f"{appdirs.user_data_dir('simdb')}/sim.db"
    )
    db_file.parent.mkdir(parents=True, exist_ok=True)
    database = Database(Database.DBMS.SQLITE, file=db_file)
    try:
        check_migrations(database.engine)
    except DatabaseUninitializedError as e:
        if Confirm.ask("Local database has not been initialized. Initialize now?"):
            run_migrations(database.engine)
        else:
            raise e
    except DatabaseTooNewError as e:
        raise DatabaseTooNewError(
            f"Your local database {db_file} was set up by a newer version of SimDB. "
            "Upgrade SimDB to use it. To keep using this version instead, restore "
            f"an older copy from {db_file.parent / 'backups'} if there is one, or "
            f"move {db_file} aside to start a new local database."
        ) from e
    except DatabaseOutdatedError as e:
        if Confirm.ask("Local database schema is out of date. Run migrations now?"):
            backup_local_db(config)
            run_migrations(database.engine)
        else:
            raise e
    # With the schema at head, apply any pending online (data) migrations. This
    # runs on every open, but is a cheap no-op once the data is up to date.
    _run_online_migrations(database, config)
    return database


def _run_online_migrations(database: Database, config: Config) -> None:
    """Apply online (data) migrations to the local database.

    Recalculates any checksums still stored in the legacy (bare-hex) format.
    """
    results = run_online_migrations(database, config)
    changed = sum(results.values())
    if changed:
        print(f"Recalculated {changed} local checksum(s).")


def get_db(config: Config) -> Database:
    db_type = config.get_option("database.type")
    if db_type == "postgres":
        args = config.get_section("database")
        return Database(
            Database.DBMS.POSTGRESQL,
            **args,
        )
    elif db_type == "sqlite":
        db_dir = appdirs.user_data_dir("simdb")
        file_str = config.get_string_option("database.file", default=None)
        file = Path(file_str) if file_str else Path(db_dir, "remote.db")
        file.parent.mkdir(parents=True, exist_ok=True)
        return Database(Database.DBMS.SQLITE, file=file)
    else:
        raise RuntimeError(f"Unknown database type in configuration: {db_type}.")


def backup_local_db(config: Config):
    db_file = Path(
        config.get_string_option("db.file", default=None)
        or f"{appdirs.user_data_dir('simdb')}/sim.db"
    )
    if not db_file.exists():
        print("[warning]: No current database found, skipping backup.")

    db_backups = db_file.parent / "backups"
    db_backups.mkdir(parents=True, exist_ok=True)

    db_backup_file = db_backups / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.db"
    shutil.copyfile(db_file, db_backup_file)
    print(f"Stored database backup in: {db_backup_file}")
