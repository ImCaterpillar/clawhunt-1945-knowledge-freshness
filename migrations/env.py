import os

from alembic import context
from sqlalchemy import create_engine

from freshness_schema import metadata


def migrate():
    engine = create_engine(os.environ["KB_DATABASE_URL"], hide_parameters=True)
    try:
        with engine.connect() as db:
            context.configure(connection=db, target_metadata=metadata, compare_server_default=True)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


migrate()
