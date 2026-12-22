"""
Recompute MPHAvg and Ranking for every row in sAKC.Results.

Produces the same values as sAKC.sp_UpdateMPHAvgAndRanking, which compares each
result with every other result in its breed and year and takes over five hours.
This version works out all values in temp tables first, then updates only the
rows whose values changed.

MPHAvg:  average of the dog's top 3 speeds that year, up to and including the
         event date (0 when there are none).
Ranking: 1 + the number of distinct higher MPHAvg values for the same breed and
         year, up to and including the event date.

The ranking trigger must be disabled while this writes. With it enabled, each
UPDATE would run the slow procedure, so the script refuses to write.
"""
import argparse
import sys
import time

import pyodbc

SERVER = r"localhost\SQLEXPRESS"
DATABASE = "FastCAT"
RESULTS = "[sAKC].[Results]"
DOGS = "[sAKC].[Dogs]"
EVENTS = "[sAKC].[Events]"
TRIGGER = "tr_Results_UpdateMPHAvgRanking"


def connect(timeout_seconds):
    conn = pyodbc.connect(
        "DRIVER={ODBC Driver 17 for SQL Server};"
        f"SERVER={SERVER};DATABASE={DATABASE};Trusted_Connection=yes;",
        autocommit=True,
    )
    conn.timeout = timeout_seconds
    return conn


def run_step(cursor, label, sql):
    started = time.time()
    cursor.execute(sql)
    print(f"  {label}: {time.time() - started:.0f}s", flush=True)


def compute(cursor, results_table=RESULTS):
    """Fill #calc with the current and correct values for every result."""
    run_step(cursor, "read results", f"""
        SELECT r.ResultID, r.DogsID, d.Breed, e.Year, e.EventDate, r.Speed,
               r.MPHAvg AS OldAvg, r.Ranking AS OldRank
        INTO #src
        FROM {results_table} r
        JOIN {DOGS} d ON d.DogsID = r.DogsID
        JOIN {EVENTS} e ON e.EventID = r.EventID
    """)
    cursor.execute("CREATE CLUSTERED INDEX ix ON #src (DogsID, Year, Speed DESC)")

    run_step(cursor, "top-3 averages", """
        SELECT k.DogsID, k.Year, k.EventDate,
               CAST(ISNULL(t.TopAvg, 0) AS decimal(10,2)) AS NewAvg
        INTO #avg
        FROM (SELECT DISTINCT DogsID, Year, EventDate FROM #src) k
        OUTER APPLY (
            SELECT AVG(CAST(top3.Speed AS decimal(10,2))) AS TopAvg
            FROM (
                SELECT TOP 3 s.Speed
                FROM #src s
                WHERE s.DogsID = k.DogsID AND s.Year = k.Year
                  AND s.EventDate <= k.EventDate AND s.Speed > 0
                ORDER BY s.Speed DESC
            ) top3
        ) t
    """)

    run_step(cursor, "attach averages", """
        SELECT s.ResultID, s.Breed, s.Year, s.EventDate, s.OldAvg, s.OldRank, a.NewAvg
        INTO #new
        FROM #src s
        JOIN #avg a
          ON a.DogsID = s.DogsID
         AND EXISTS (SELECT a.Year, a.EventDate INTERSECT SELECT s.Year, s.EventDate)
    """)

    # A distinct average counts from the first date it appears in the breed and year.
    run_step(cursor, "distinct averages", """
        SELECT Breed, Year, NewAvg, MIN(EventDate) AS FirstDate
        INTO #vals
        FROM #new
        WHERE Breed IS NOT NULL AND Year IS NOT NULL
        GROUP BY Breed, Year, NewAvg
    """)
    cursor.execute("CREATE CLUSTERED INDEX ix ON #vals (Breed, Year, NewAvg)")

    run_step(cursor, "rankings", """
        SELECT k.Breed, k.Year, k.EventDate, k.NewAvg, c.Higher + 1 AS NewRank
        INTO #rank
        FROM (
            SELECT DISTINCT Breed, Year, EventDate, NewAvg
            FROM #new
            WHERE Breed IS NOT NULL AND Year IS NOT NULL
        ) k
        CROSS APPLY (
            SELECT COUNT(*) AS Higher
            FROM #vals v
            WHERE v.Breed = k.Breed AND v.Year = k.Year
              AND v.NewAvg > k.NewAvg AND v.FirstDate <= k.EventDate
        ) c
    """)

    # No matching rank leaves NULL, as the procedure does without a breed or year.
    run_step(cursor, "attach rankings", """
        SELECT n.ResultID, n.Year, n.NewAvg, k.NewRank,
               CASE WHEN EXISTS (SELECT n.OldAvg INTERSECT SELECT n.NewAvg)
                    THEN 0 ELSE 1 END AS AvgChanged,
               CASE WHEN EXISTS (SELECT n.OldRank INTERSECT SELECT k.NewRank)
                    THEN 0 ELSE 1 END AS RankChanged
        INTO #calc
        FROM #new n
        LEFT JOIN #rank k
          ON k.Breed = n.Breed AND k.Year = n.Year AND k.NewAvg = n.NewAvg
         AND EXISTS (SELECT k.EventDate INTERSECT SELECT n.EventDate)
    """)


def summarize(cursor):
    """Return (total, changed, average_changed, ranking_changed)."""
    cursor.execute("""
        SELECT COUNT(*),
               ISNULL(SUM(CASE WHEN AvgChanged = 1 OR RankChanged = 1 THEN 1 ELSE 0 END), 0),
               ISNULL(SUM(AvgChanged), 0),
               ISNULL(SUM(RankChanged), 0)
        FROM #calc
    """)
    return tuple(cursor.fetchone())


def write_changes(cursor, results_table=RESULTS):
    """Update changed rows, one year per transaction. Returns rows updated."""
    cursor.execute("""
        SELECT ResultID, Year, NewAvg, NewRank INTO #todo
        FROM #calc WHERE AvgChanged = 1 OR RankChanged = 1
    """)
    cursor.execute("CREATE UNIQUE CLUSTERED INDEX ix ON #todo (ResultID)")
    cursor.execute("SELECT DISTINCT Year FROM #todo ORDER BY Year")
    updated = 0
    for (year,) in cursor.fetchall():
        cursor.execute(
            f"""
            UPDATE r
            SET r.MPHAvg = t.NewAvg, r.Ranking = t.NewRank
            FROM {results_table} r
            JOIN #todo t ON t.ResultID = r.ResultID
            WHERE EXISTS (SELECT t.Year INTERSECT SELECT CAST(? AS int))
            """,
            year,
        )
        print(f"  {year}: updated {cursor.rowcount} rows", flush=True)
        updated += cursor.rowcount
    return updated


def trigger_enabled(cursor):
    cursor.execute(
        "SELECT COUNT(*) FROM sys.triggers WHERE name = ? AND is_disabled = 0", TRIGGER
    )
    return cursor.fetchone()[0] > 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="Report how many rows are out of date without writing")
    parser.add_argument("--timeout", type=int, default=3600,
                        help="Seconds allowed for any one statement")
    parser.add_argument("--results-table", default=RESULTS,
                        help="Results table to read and update; for testing against a copy")
    args = parser.parse_args()

    conn = connect(args.timeout)
    try:
        cursor = conn.cursor()
        on_copy = args.results_table != RESULTS
        if not args.check and not on_copy and trigger_enabled(cursor):
            print(f"ERROR: {TRIGGER} is enabled. Disable it first.", flush=True)
            return 1

        started = time.time()
        compute(cursor, args.results_table)
        total, changed, avg_changed, rank_changed = summarize(cursor)
        print(
            f"Checked {total} results in {time.time() - started:.0f}s: {changed} out of date "
            f"(MPHAvg {avg_changed}, Ranking {rank_changed})",
            flush=True,
        )
        if args.check or not changed:
            return 0
        print(f"Updated {write_changes(cursor, args.results_table)} rows in {time.time() - started:.0f}s total", flush=True)
        return 0
    except pyodbc.Error as exc:
        print(f"ERROR: ranking recompute failed: {exc}", flush=True)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
