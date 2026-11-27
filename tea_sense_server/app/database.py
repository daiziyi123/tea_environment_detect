"""Engine creation and dialect-specific schema administration."""
from contextlib import contextmanager
from pathlib import Path
import re

from sqlalchemy import URL, create_engine, event, inspect
from sqlalchemy.schema import CreateColumn
from sqlalchemy.pool import NullPool

from .db_schema import build_tables


def open_engine(settings):
    common = dict(hide_parameters=True)
    if settings.db_backend == "sqlite":
        return sqlite_engine(settings.database)
    connect = dict(connect_timeout=settings.mysql_connect_timeout, read_timeout=settings.mysql_query_timeout,
                   write_timeout=settings.mysql_query_timeout, init_command="SET time_zone = '+00:00'")
    if settings.mysql_ssl_ca:
        connect.update(ssl_ca=str(settings.mysql_ssl_ca), ssl_verify_cert=True, ssl_verify_identity=True)
    url = URL.create("mysql+pymysql", username=settings.mysql_username, password=settings.mysql_password,
                     host=settings.mysql_host, port=settings.mysql_port, database=settings.mysql_database,
                     query={"charset": settings.mysql_charset})
    return create_engine(url, connect_args=connect, pool_pre_ping=True, pool_recycle=settings.mysql_pool_recycle,
                         pool_size=settings.mysql_pool_size, max_overflow=settings.mysql_max_overflow,
                         pool_timeout=settings.mysql_pool_timeout, isolation_level="READ COMMITTED", **common)


def sqlite_engine(path):
    engine = create_engine(URL.create("sqlite+pysqlite", database=str(path)), hide_parameters=True, poolclass=NullPool,
                           connect_args={"timeout": 10, "check_same_thread": False})

    @event.listens_for(engine, "connect")
    def configure(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")
    return engine


@contextmanager
def write_transaction(engine):
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            conn.begin()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def mysql_version(engine):
    with engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT VERSION()").scalar_one()
    numeric = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    if not numeric or "mariadb" in version.lower() or tuple(map(int, numeric.groups())) < (5, 7, 9):
        raise ValueError("Tea Sense requires MySQL 5.7.9 or later; check the configured engine")
    return version


def verify_schema(engine, tables):
    schema = inspect(engine)
    tables_present = set(schema.get_table_names())
    for table in tables.metadata.sorted_tables:
        if table.name not in tables_present or not set(table.c.keys()) <= {
                col["name"] for col in schema.get_columns(table.name)}:
            raise RuntimeError(f"Schema missing or outdated: {table.name}; initialize with the schema administrator")
    if engine.dialect.name == "mysql":
        for table in tables.metadata.sorted_tables:
            if schema.get_table_options(table.name).get("mysql_engine", "").upper() != "INNODB":
                raise RuntimeError(f"Table must use InnoDB: {table.name}")
        columns = ("device_id", "batch_id")
        indexes = schema.get_indexes(tables.batches.name)
        if not any(index["unique"] and tuple(index["column_names"]) == columns for index in indexes):
            raise RuntimeError("Unique batch identity index is missing")


def initialize_sqlite(engine, tables, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    tables.metadata.create_all(engine)
    with write_transaction(engine) as conn:
        schema = inspect(conn)
        for table in tables.metadata.sorted_tables:
            existing = {column["name"] for column in schema.get_columns(table.name)}
            for column in table.columns:
                if column.name not in existing:
                    declaration = str(CreateColumn(column).compile(dialect=conn.dialect))
                    conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {declaration}')
            for index in table.indexes:
                index.create(conn, checkfirst=True)


def init_mysql_schema(settings):
    engine = open_engine(settings)
    try:
        version = mysql_version(engine)
        tables = build_tables("mysql")
        tables.metadata.create_all(engine)
        verify_schema(engine, tables)
        return version
    finally:
        engine.dispose()


if __name__ == "__main__":
    import argparse

    from .config import Settings

    parser = argparse.ArgumentParser(description="Initialize the configured Tea Sense MySQL schema")
    parser.add_argument("--init-mysql", action="store_true", required=True)
    parser.parse_args()
    settings = Settings.from_env(load_file=False)
    if settings.db_backend != "mysql":
        parser.error("Set DB_BACKEND=mysql and MYSQL_* explicitly")
    try:
        print("MySQL schema ready, server version", init_mysql_schema(settings))
    except Exception as error:
        parser.exit(1, f"Schema initialization failed ({type(error).__name__}); check credentials, network and schema grants\n")
