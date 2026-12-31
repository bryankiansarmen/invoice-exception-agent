"""What every part of the program that uses the database has in common."""

import psycopg


def explain(error: psycopg.Error) -> str:
    if error.sqlstate:
        # The database answered, so it is running.
        return f"The database reported a problem: {error}\nRun the same command again."
    return (
        f"Could not use the database: {error}\n"
        "Start it with `docker compose up -d db`, or check DATABASE_URL if you set it."
    )
