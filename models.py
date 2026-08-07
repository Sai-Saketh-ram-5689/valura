from typing import List, Dict, Optional, Any
from pydantic import BaseModel, Field
from decimal import Decimal

class Leg(BaseModel):
    account: str
    customer_id: str
    debit: str
    credit: str

class Posting(BaseModel):
    event_id: str
    legs: List[Leg]

class PostingsRequest(BaseModel):
    postings: List[Posting]

class PositionState(BaseModel):
    quantity: str
    cost_basis: str

class CustomerState(BaseModel):
    wallet_cash: str
    cash_hold: str
    positions: Dict[str, PositionState]

class CheckpointResponse(BaseModel):
    checkpoint_id: str
    trial_balance: Dict[str, str]
    customers: Dict[str, CustomerState]
    open_order_routes: Dict[str, str]

class Event(BaseModel):
    offset: int
    event_id: str
    type: str
    payload: Dict[str, Any]
    backdated_days: Optional[int] = None
