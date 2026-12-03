"""Shared SQLAlchemy instance and schema initialisation for Heat Shield."""

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect

db = SQLAlchemy()


def create_db(app):
    """Attach the shared db to a Flask app and return it."""
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///heatshield.db"
    db.init_app(app)
    return db


def init_db():
    """Create missing tables and upgrade existing support requests in place."""
    with db.engine.begin() as connection:
        # Lock SQLite before checking the schema so concurrent upgrades serialize.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        db.metadata.create_all(connection)
        columns = inspect(connection).get_columns("support_request")
        if not any(column["name"] == "first_started_at" for column in columns):
            connection.exec_driver_sql(
                "ALTER TABLE support_request ADD COLUMN first_started_at VARCHAR(32)"
            )
