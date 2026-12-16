from alembic import context
from sqlalchemy import text

from hub.db import database_engine

with database_engine().begin() as connection:
    # Multiple local hosts may start against the same database at once.
    connection.execute(text("SELECT pg_advisory_xact_lock(1095323725, 1)"))
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
