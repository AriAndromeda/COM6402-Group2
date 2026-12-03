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
    """Create missing tables and upgrade existing schemas in place."""
    with db.engine.begin() as connection:
        # Lock SQLite before checking the schema so concurrent upgrades serialize.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        db.metadata.create_all(connection)
        columns = inspect(connection).get_columns("support_request")
        if not any(column["name"] == "first_started_at" for column in columns):
            connection.exec_driver_sql(
                "ALTER TABLE support_request ADD COLUMN first_started_at VARCHAR(32)"
            )
        # US08c: upgrade existing triage_draft tables from US08b-only schemas.
        table_names = inspect(connection).get_table_names()
        if "triage_draft" in table_names:
            draft_columns = {
                column["name"]
                for column in inspect(connection).get_columns("triage_draft")
            }
            for name, sql_type in (
                ("last_edited_by_staff_id", "INTEGER"),
                ("staff_assessment_edited", "BOOLEAN DEFAULT 0 NOT NULL"),
                ("decided_by_staff_id", "INTEGER"),
                ("decided_at", "DATETIME"),
                ("decision_note", "TEXT"),
                ("origin", "VARCHAR(12) DEFAULT 'ai' NOT NULL"),
                ("original_snapshot", "TEXT"),
                ("reviewed_request_updated_at", "DATETIME"),
                ("revision", "INTEGER DEFAULT 0 NOT NULL"),
            ):
                if name not in draft_columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE triage_draft ADD COLUMN {name} {sql_type}"
                    )
