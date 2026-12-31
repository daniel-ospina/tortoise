"""Linux-only isolated Splink execution. Input contains no identifiers or raw records."""

from __future__ import annotations

import sys

if sys.version_info < (3, 12):  # noqa: UP036 — guard before native imports
    raise SystemExit(
        f"tools/_entity_linkage_worker.py requires Python >= 3.12 (got "
        f"{sys.version_info[0]}.{sys.version_info[1]}) — run it as "
        "`uv run python tools/_entity_linkage_worker.py` with the linkage extra and JSON input"
    )


def main():
    import os
    import resource

    cap = 512_000_000
    resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})

    import json
    from pathlib import Path

    import duckdb
    from splink import DuckDBAPI, Linker, SettingsCreator, block_on
    from splink import comparison_library as cl

    prior, rates, vectors = json.load(sys.stdin)
    columns = [f"feature_{i}" for i in range(len(rates))]
    settings = SettingsCreator(
        link_type="dedupe_only",
        probability_two_random_records_match=prior,
        comparisons=[
            cl.ExactMatch(column).configure(m_probabilities=[m, 1 - m], u_probabilities=[u, 1 - u])
            for column, (m, u) in zip(columns, rates, strict=True)
        ],
        blocking_rules_to_generate_predictions=[block_on("pair_no")],
        retain_intermediate_calculation_columns=True,
    )
    # Each pair has its own block. Null on either side contributes zero bits.
    records = []
    for i, vector in enumerate(vectors):
        records.append((2 * i, i, *[1 if level is not None else None for level in vector]))
        records.append((2 * i + 1, i, *vector))
    with duckdb.connect(
        config={
            "threads": 1,
            "memory_limit": "96MB",
            "max_temp_directory_size": "0B",
            "enable_external_access": False,
        }
    ) as con:
        names = ["unique_id", "pair_no", *columns]
        fields = ", ".join(f"unnest(?::INTEGER[]) AS {name}" for name in names)
        con.execute("CREATE TABLE records AS SELECT " + fields, list(zip(*records, strict=True)))
        table = DuckDBAPI(con).table_to_splink_dataframe("records", "records")
        predictions = Linker(table, settings, log_level=None).inference.predict().as_record_list()
        output = [
            [
                p["unique_id_l"],
                p["unique_id_r"],
                p["match_probability"],
                [p[f"mw_{column}"] for column in columns],
            ]
            for p in predictions
        ]
    # Linux ru_maxrss can include the launcher's pre-exec address space.
    # VmHWM belongs to the current memory map and is reported in KiB.
    status = Path("/proc/self/status").read_text().splitlines()
    peak = next(int(line.split()[1]) for line in status if line.startswith("VmHWM:"))
    json.dump([output, peak], sys.stdout, allow_nan=False)


if __name__ == "__main__":
    main()
