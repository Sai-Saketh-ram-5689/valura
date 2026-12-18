import os
import sys
import time
from decimal import Decimal
from ledger.engine import LedgerEngine
from ledger.processor import EventProcessor
from api.client import LedgerClient
from models import Event

try:  # optional: load LEDGER_API_KEY from a local .env file
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_URL = "https://hiring-arena.twocc.in/ledger" # Assuming this from the spec
API_KEY = os.environ.get("LEDGER_API_KEY", "")
MODE = "practice"

def run_ledger(engine, processor, client, start_offset):
    last_offset = start_offset
    pending_postings = []
    MAX_BATCH = 100 # Batching for efficiency, max 500 per spec

    def flush_postings():
        if not pending_postings:
            return
        try:
            res = client.post_postings(pending_postings)
            if isinstance(res, dict) and res.get("duplicate"):
                pass
            pending_postings.clear()
        except Exception as post_err:
            print(f"Error posting batch: {post_err}")
            # In a production system we might want more robust retry or partial failure handling
            pending_postings.clear()

    try:
        for event in client.stream_events(from_offset=last_offset + 1):
            e_type = event.get("type")
            e_id = event.get("event_id")
            offset = event.get("offset")
            
            if offset is not None:
                last_offset = offset

            if e_type == "stream_open":
                print(f"Stream opened: {event.get('payload')}")
                continue
            
            if e_type == "stream_reset":
                flush_postings()
                new_offset = event["payload"]["offset"]
                print(f"Stream reset to {new_offset}")
                return new_offset - 1
                
            if e_type == "stream_end":
                flush_postings()
                print("Stream ended.")
                return None
                
            if e_type == "checkpoint_request":
                flush_postings()
                cp_id = event["payload"]["checkpoint_id"]
                as_of = event["payload"].get("as_of_event_id")
                
                print(f"Checkpoint request: {cp_id} (As-of: {as_of})")
                
                if as_of:
                    state = engine.get_as_of_state(as_of, cp_id)
                else:
                    state = engine.get_checkpoint_state(cp_id)
                
                client.post_checkpoint(state)
                continue

            # Ledger events
            legs = processor.process_event(event)
            
            # Queue for batching
            if legs or e_id not in processor.rejections:
                pending_postings.append({"event_id": e_id, "legs": legs})
                if len(pending_postings) >= MAX_BATCH:
                    flush_postings()
            
            # If no new events for a while, we might want a timeout-based flush.
            # But the client.stream_events is blocking.
            # For simplicity, we flush before checkpoints and resets.

        flush_postings()
        return last_offset
    except Exception as e:
        print(f"Stream error: {e}")
        return last_offset

def main():
    if not API_KEY:
        sys.exit("LEDGER_API_KEY is not set. Copy .env.example to .env and add your key, or export it.")
    engine = LedgerEngine()
    processor = EventProcessor(engine)
    client = LedgerClient(BASE_URL, API_KEY, MODE)
    
    offset = -1
    print(f"Starting Ledger Arena in {MODE} mode...", flush=True)
    
    while offset is not None:
        offset = run_ledger(engine, processor, client, offset)
        if offset is not None:
            print(f"Reconnecting from offset {offset + 1}...")
            time.sleep(1)

if __name__ == "__main__":
    main()
