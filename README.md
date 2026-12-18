# Valura Ledger

An event-driven ledger for a brokerage wallet, built for a take-home assignment. It reads a stream of account
events from the assignment's API and turns each one into balanced double-entry postings.

## What it handles

- **Deposits and withdrawals**, including foreign-currency deposits
- **Orders**: cash holds when an order is placed, partial hold releases, and fills
- **Positions** as cost-basis lots, sold first-in first-out
- **Reversals** of earlier events, using the stored posting legs
- **As-of snapshots** of an account at a given event
- **Stream control**: offsets, `stream_reset` handling and batched posting (up to 100 postings per request)

All amounts use Python's `Decimal`. Cash is rounded to cents and quantities to six decimal places, half-up.

## Structure

```text
main.py              stream loop: read events, post batches, handle resets
api/client.py        HTTP client for the stream, postings and checkpoint endpoints
ledger/engine.py     balances, customer books, lots, holds and history
ledger/processor.py  event → posting legs (debit / credit per account)
models.py            event model
tests/               unit tests for the engine and processor
```

## Run the tests

```bash
pip install -r requirements.txt pytest
python -m pytest tests -q        # 7 tests
```

The tests cover deposits, buy fills, FIFO sells, reversals, an FX edge case, as-of snapshots and partial hold
release. They run offline.

## Run against the API

`main.py` connects to the assignment's ledger service and needs an API key issued by that platform. It reads
`LEDGER_API_KEY` from the environment or from a local `.env` file, and exits with a message if the key is missing.

```bash
cp .env.example .env             # then set LEDGER_API_KEY
python main.py
```

## Limitations

- Written for one assignment's event schema and API. It is not a general-purpose ledger.
- Failed posting batches are logged and dropped rather than retried.
