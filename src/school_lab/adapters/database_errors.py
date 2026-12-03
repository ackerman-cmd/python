from asyncpg import exceptions as pg  # type: ignore[import-untyped]
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

DATABASE_UNAVAILABLE = (
    OSError,
    OperationalError,
    InterfaceError,
    pg.PostgresConnectionError,
    pg.CannotConnectNowError,
    pg.ObjectNotInPrerequisiteStateError,
    pg.TooManyConnectionsError,
    pg.AdminShutdownError,
    pg.CrashShutdownError,
)


def database_unavailable(error: DBAPIError) -> bool:
    state = getattr(error.orig, "sqlstate", None) or ""
    return (
        error.connection_invalidated
        or isinstance(error, (OperationalError, InterfaceError))
        or state.startswith(("08", "53"))
        or state in {"40001", "40P01", "55000", "57P01", "57P02", "57P03"}
    )
