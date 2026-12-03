"""Entrypoint for the host daily scheduler."""

from dataclasses import asdict
from importlib import import_module
import json
import os
from uuid import UUID

from sqlalchemy import MetaData, Table, create_engine

from freshness import external_policy_code, policy_mode, run_daily


def main() -> None:
    module_path, function = os.environ["KB_NOTICE_ADAPTER"].split(":", maxsplit=1)
    notify = getattr(import_module(module_path), function)
    if not callable(notify):
        raise ValueError("KB_NOTICE_ADAPTER must refer to a callable")
    actor = UUID(os.environ["KB_SERVICE_ACTOR_ID"])
    category_code = external_policy_code()
    policy_mode()
    engine = create_engine(os.environ["KB_DATABASE_URL"], hide_parameters=True)
    try:
        documents = Table(
            os.environ.get("KB_DOCUMENTS_TABLE", "kb_document"),
            MetaData(),
            schema=os.environ.get("KB_DOCUMENTS_SCHEMA"),
            autoload_with=engine,
        )
        categories = Table(
            os.environ.get("KB_CATEGORIES_TABLE", "kb_category"),
            documents.metadata,
            schema=documents.schema,
            autoload_with=engine,
        )
        result = run_daily(engine, documents, categories, actor, notify, category_code=category_code)
        print(json.dumps({"result": asdict(result)}))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
