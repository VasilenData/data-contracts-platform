# Data contracts platform

[![ci](https://github.com/VasilenData/data-contracts-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/VasilenData/data-contracts-platform/actions/workflows/ci.yml)

**A YAML CLI for checking datasets against producer-defined rules and reviewing contract changes that could break consumers.**

[Download the January sample](https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2023-01.parquet) · [CI](https://github.com/VasilenData/data-contracts-platform/actions/workflows/ci.yml) · [Full evidence](docs/DETAILS.md)

## Result

- A contract fitted to January 2023 (3,066,766 public TLC rows) was run unchanged across all 12 months. It flagged `passenger_count` and `RatecodeID` changing from doubles to integers after January, and `VendorID` 6 appearing from February ([monthly results](measurements/real_months.json)).
- The dbt importer mapped all 11 tests and typed 20 columns from `fct_trips`. A DuckDB reproduction passed all 12 months and caught 4 of 5 injected defect types. It missed duplicate `trip_id` values because the dbt schema had no `unique` test ([import result](measurements/dbt_import_taxi_fct_trips.yaml)).
- In the Airflow test on 2023 files, January passed and the other 11 months failed with 11 alerts and 0 retries. A missing data folder caused 36 retry attempts, 12 task failures and 12 alerts ([run results](measurements/airflow_runs.json)).
- One-scan timing depends on file format. On a 500,000-row CSV, it took 0.275 s versus 3.374 s for separate queries, about 12x faster. On a 3.07M-row January Parquet file, the single scan was slower: 0.78 s versus 0.566 s ([measurement script](scripts/measure.py)).

## Run it

The public TLC sample is not stored in the repository. Download it from the first link, then run:

```bash
pip install .
datacontracts validate contracts/yellow_taxi_v1.yaml yellow_tripdata_2023-01.parquet
datacontracts diff contracts/yellow_taxi_v1.yaml contracts/yellow_taxi_v2.yaml
```

## Decisions

1. **DuckDB SQL predicates, not a Python row loop.** One scan returns counts for all rules and reads CSV and Parquet directly. The trade-off is that a single scan is not fastest for every format.
2. **Set tolerances per rule.** `max_violation_rate` makes accepted data variation visible in the contract rather than hiding it in code. The trade-off is that thresholds need judgment.
3. **Diff rules, not data.** Comparing two YAML files lets the diff run in a pull request without the dataset. It cannot see which consumers use each column, so “breaking” means it could break a consumer, not that it will.

## Limits

- Real-data checks use public NYC TLC records; tests also use synthetic data. The contract was fitted on one month, and its thresholds are choices. Later failures show January was not representative of the year, not that the TLC data is bad.
- The project uses local files. The Airflow DAG was tested locally as a demonstration; it is not deployed or scheduled, and it is not wired to a warehouse or catalog. The dbt warehouse is not shipped; the importer demonstration rebuilds the model in DuckDB, not with `dbt run`.
- Throughput is reported only for the comparisons above. Monthly timings ran on a shared one-core sandbox and are not comparable across files. The single-scan approach is not faster in general.
- SQL checks are trusted input, so do not load untrusted contracts. `diff` does not know actual consumer dependencies. Supported types are coarse; there is no decimal precision or nested type support.

More: [Full evidence](docs/DETAILS.md) · [drift chart](reports/drift.png) · [January contract](contracts/yellow_taxi_v1.yaml) · [Airflow measurements](measurements/airflow_runs.json)

**Stack:** Python, DuckDB, SQL, YAML, pytest, Apache Airflow, dbt, GitHub Actions.

MIT licensed. Data: NYC Taxi and Limousine Commission trip records (public).
