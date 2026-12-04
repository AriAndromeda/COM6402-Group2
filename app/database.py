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
        additions = {
            "support_request": {
                "first_started_at": "VARCHAR(32)",
                "requester_name": "TEXT",
                "merged_into_id": "INTEGER REFERENCES support_request (id)",
                "original_at_merge": "TEXT",
            },
            "booking": {"cancellation_reason": "TEXT"},
            "triage_draft": {
                "last_edited_by_staff_id": "INTEGER",
                "staff_assessment_edited": "BOOLEAN DEFAULT 0 NOT NULL",
                "decided_by_staff_id": "INTEGER",
                "decided_at": "DATETIME",
                "decision_note": "TEXT",
                "origin": "VARCHAR(12) DEFAULT 'ai' NOT NULL",
                "original_snapshot": "TEXT",
                "reviewed_request_updated_at": "DATETIME",
                "revision": "INTEGER DEFAULT 0 NOT NULL",
            },
        }
        inspector = inspect(connection)
        for table, fields in additions.items():
            columns = {column["name"] for column in inspector.get_columns(table)}
            for name, definition in fields.items():
                if name not in columns:
                    connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_support_request_merged_into_id ON support_request (merged_into_id)"
        )
