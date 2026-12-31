"""Build an independent review database for legacy snapshot date mismatches.

The input is opened read-only, including its committed WAL contents. The
review copy keeps the original history and a separate verified candidate
table. Legacy rows without corroborating evidence are listed for review.
"""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def _restore_verified_matches(review: sqlite3.Connection, prior: Path) -> None:
    """Reuse dated evidence only for unchanged legacy observations."""
    review.execute("ATTACH DATABASE ? AS prior", (prior.resolve(strict=True).as_uri() + "?mode=ro",))
    columns = [r[1] for r in review.execute("PRAGMA prior.table_info(fundamentals_pit)")]
    if not columns or not all(name.isidentifier() for name in columns):
        raise ValueError("Unexpected prior PIT schema")
    same_inputs = " AND ".join(
        f'p."{name}" IS original."{name}"' for name in columns
    )
    review.execute(f"""
        WITH confirmed AS MATERIALIZED (
            SELECT p.symbol, p.as_of_date, a.candidate_as_of_date, a.matched_source_date
            FROM prior.pit_reconciliation_audit a
            JOIN prior.fundamentals_pit original
              ON a.symbol = original.symbol AND a.original_as_of_date = original.as_of_date
            JOIN fundamentals_pit p
              ON p.symbol = original.symbol AND p.as_of_date = original.as_of_date
            JOIN prior.fundamentals_pit_reconciled r
              ON r.symbol = a.symbol AND r.as_of_date = a.candidate_as_of_date
             AND r.source_as_of_date = a.matched_source_date
            WHERE a.status IN ('verified_current_match', 'verified_prior_match')
              AND a.candidate_as_of_date = DATE(p.source_updated_at)
              AND DATE(a.matched_source_date, '+0 days') = a.matched_source_date
              AND a.matched_source_date <= a.candidate_as_of_date
              AND {same_inputs}
        )
        UPDATE pit_reconciliation_audit AS audit
        SET status = 'verified_prior_match', matched_source_date = confirmed.matched_source_date
        FROM confirmed
        WHERE audit.status = 'source_unverified' AND confirmed.symbol = audit.symbol
          AND confirmed.as_of_date = audit.original_as_of_date
          AND confirmed.candidate_as_of_date = audit.capture_date
    """)


def reconcile(source: Path, destination: Path, *, prior_review: Path | None = None) -> dict[str, int]:
    source = source.resolve(strict=True)
    destination = destination.resolve()
    # Exclusive creation also protects a concurrent invocation.
    destination.touch(exist_ok=False)

    with (
        closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as origin,
        closing(sqlite3.connect(destination.as_uri(), uri=True)) as review,
    ):
        origin.backup(review)
        with review:
            review.execute("BEGIN IMMEDIATE")
            # New snapshots already contain independent capture and source
            # dates, while existing production databases may predate those columns.
            columns = {row[1] for row in review.execute("PRAGMA table_info(fundamentals_pit)")}
            for name in ("source_as_of_date", "report_date", "batch_id"):
                if name not in columns:
                    review.execute(f"ALTER TABLE fundamentals_pit ADD COLUMN {name} TEXT")

            review.execute("""
                CREATE TABLE pit_reconciliation_audit AS
                SELECT p.symbol,
                       p.as_of_date AS original_as_of_date,
                       DATE(p.source_updated_at) AS capture_date,
                       CASE WHEN p.batch_id IS NOT NULL THEN p.as_of_date
                            ELSE DATE(p.source_updated_at) END AS candidate_as_of_date,
                       m.as_of_date AS matched_source_date,
                       CASE
                           WHEN p.batch_id IS NOT NULL THEN 'already_validated'
                           WHEN DATE(p.source_updated_at) IS NULL THEN 'missing_capture_date'
                           WHEN m.symbol IS NULL THEN 'source_unverified'
                           WHEN DATE(m.as_of_date) IS NULL
                                OR DATE(m.as_of_date, '+0 days') <> m.as_of_date
                               THEN 'invalid_source_date'
                           WHEN DATE(m.as_of_date) > DATE(p.source_updated_at)
                               THEN 'source_after_capture'
                           ELSE 'verified_current_match'
                       END AS status
                FROM fundamentals_pit AS p
                LEFT JOIN multibaggers AS m
                  ON m.symbol = p.symbol
                 AND DATETIME(m.updated_at) = DATETIME(p.source_updated_at)
                 AND m.price = p.price AND m.score = p.score
            """)
            if prior_review is not None:
                _restore_verified_matches(review, prior_review)
            review.execute("""
                CREATE TABLE fundamentals_pit_reconciled AS
                SELECT * FROM fundamentals_pit WHERE 0
            """)
            # Only verified rows are copied across. The original table stays
            # intact, including rows whose source dates cannot be recovered.
            names = [row[1] for row in review.execute("PRAGMA table_info(fundamentals_pit)")]
            select_values = {
                "as_of_date": "a.candidate_as_of_date",
                "source_as_of_date": """CASE WHEN a.status = 'already_validated' THEN p.source_as_of_date
                                             ELSE a.matched_source_date END""",
            }
            expressions = ", ".join(select_values.get(name, f'p."{name}"') for name in names)
            review.execute(f"""
                INSERT INTO fundamentals_pit_reconciled
                SELECT {expressions}
                FROM fundamentals_pit p
                JOIN pit_reconciliation_audit a
                  ON p.symbol = a.symbol AND p.as_of_date = a.original_as_of_date
                WHERE a.status IN ('already_validated', 'verified_current_match', 'verified_prior_match')
            """)
            # Ambiguous multiple observations for the same day must be
            # investigated rather than collapsed by an arbitrary row order.
            review.execute("""
                UPDATE pit_reconciliation_audit
                SET status = 'ambiguous_capture_day'
                WHERE status IN ('already_validated', 'verified_current_match', 'verified_prior_match')
                  AND (symbol, candidate_as_of_date) IN (
                      SELECT symbol, as_of_date FROM fundamentals_pit_reconciled
                      GROUP BY symbol, as_of_date HAVING COUNT(*) > 1
                  )
            """)
            review.execute("""
                DELETE FROM fundamentals_pit_reconciled
                WHERE (symbol, as_of_date) IN (
                    SELECT symbol, as_of_date FROM fundamentals_pit_reconciled
                    GROUP BY symbol, as_of_date HAVING COUNT(*) > 1
                )
            """)
            review.execute("""
                CREATE UNIQUE INDEX idx_reconciled_observation
                ON fundamentals_pit_reconciled(symbol, as_of_date)
            """)
            return dict(review.execute("""
                SELECT status, COUNT(*) FROM pit_reconciliation_audit GROUP BY status
            """).fetchall())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--prior-review", type=Path, help="Earlier review with verified legacy capture dates")
    args = parser.parse_args()
    for status, count in reconcile(args.source, args.destination, prior_review=args.prior_review).items():
        print(f"{status}: {count}")
