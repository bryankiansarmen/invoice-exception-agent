"""What every part of the program that uses the database has in common."""

import psycopg


def explain(error: psycopg.Error) -> str:
    return (
        f"Could not use the database: {error}\n"
        "Start it with `docker compose up -d`, or check DATABASE_URL if you set it."
    )
