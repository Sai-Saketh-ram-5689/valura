
import requests
import time
from typing import Generator
from models import Event

class LedgerClient:
    def __init__(self, base_url: str, api_key: str, mode: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.mode = mode
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

    def stream_events(self, from_offset: int = 0) -> Generator[dict, None, None]:
        url = f"{self.base_url}/v1/stream?mode={self.mode}&from={from_offset}"
        response = requests.get(url, headers=self.headers, stream=True)
        
        if response.status_code != 200:
            raise Exception(f"Failed to connect to stream: {response.status_code} {response.text}")

        # Basic SSE parsing
        current_event = {}
        for line in response.iter_lines():
            if not line:
                if current_event:
                    yield current_event
                    current_event = {}
                continue
            
            line_str = line.decode("utf-8")
            if line_str.startswith("event:"):
                current_event["type"] = line_str[6:].strip()
            elif line_str.startswith("id:"):
                current_event["id"] = line_str[3:].strip()
            elif line_str.startswith("data:"):
                data = json.loads(line_str[5:].strip())
                # The data itself contains offset, event_id, type, payload
                yield data

    def post_postings(self, postings: list):
        url = f"{self.base_url}/v1/postings?mode={self.mode}"
        payload = {"postings": postings}
        response = requests.post(url, headers=self.headers, json=payload)
        if response.status_code >= 400:
             # Try to parse error message
             try:
                 err = response.json()
                 if err.get("duplicate"):
                     return err
             except:
                 pass
             raise Exception(f"Post postings failed: {response.status_code} {response.text}")
        return response.json()

    def post_checkpoint(self, checkpoint_data: dict):
        url = f"{self.base_url}/v1/checkpoint?mode={self.mode}"
        response = requests.post(url, headers=self.headers, json=checkpoint_data)
        return response.json()
