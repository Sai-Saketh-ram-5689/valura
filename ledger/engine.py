from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional
from dataclasses import dataclass, field

def round_cent(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def round_qty(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)

@dataclass
class Lot:
    quantity: Decimal
    total_cost: Decimal

@dataclass
class CustomerBook:
    wallet_cash: Decimal = Decimal("0.00")
    cash_hold: Decimal = Decimal("0.00")
    # symbol -> list of lots
    positions: Dict[str, List[Lot]] = field(default_factory=dict)
    
    def get_qty(self, symbol: str) -> Decimal:
        return sum(lot.quantity for lot in self.positions.get(symbol, []))
    
    def get_cost(self, symbol: str) -> Decimal:
        return sum(lot.total_cost for lot in self.positions.get(symbol, []))

class LedgerEngine:
    def __init__(self):
        # account -> balance
        self.balances: Dict[str, Decimal] = {}
        # customer_id -> CustomerBook
        self.customers: Dict[str, CustomerBook] = {}
        # event_id -> legs (for reversals)
        self.history: Dict[str, List[dict]] = {}
        # order_id -> broker_id
        self.open_orders: Dict[str, str] = {}
        # order_id -> hold_amount
        self.holds: Dict[str, Decimal] = {}
        # trade_id -> amount (for settlement)
        self.unsettled_trades: Dict[str, Decimal] = {}
        # withdrawal_id -> amount
        self.pending_withdrawals: Dict[str, Decimal] = {}
        
        # for payables audit: (account, customer_id) -> accumulated
        self.payables: Dict[tuple, Decimal] = {}

    def get_position_quantity(self, customer_id: str, symbol: str) -> Decimal:
        return self.get_customer(customer_id).get_qty(symbol)
    
    def get_position_cost(self, customer_id: str, symbol: str) -> Decimal:
        return self.get_customer(customer_id).get_cost(symbol)

    def get_customer(self, customer_id: str) -> CustomerBook:
        if customer_id not in self.customers:
            self.customers[customer_id] = CustomerBook()
        return self.customers[customer_id]

    def post_leg(self, account: str, customer_id: str, debit: Decimal, credit: Decimal):
        amount = debit - credit
        self.balances[account] = self.balances.get(account, Decimal("0.00")) + amount
        
        # Track for payables audit if it's one of the payable accounts
        if account in ["2400", "2411", "2412", "2413", "2420", "2430"]:
            key = (account, customer_id)
            # Payables increase on credit, decrease on debit.
            # But the spec says "accumulated on that account", so we probably just track the balance.
            # In double entry: Liability balance = Credits - Debits.
            self.payables[key] = self.payables.get(key, Decimal("0.00")) + (credit - debit)

    def add_lot(self, customer_id: str, symbol: str, quantity: Decimal, total_cost: Decimal):
        customer = self.get_customer(customer_id)
        if symbol not in customer.positions:
            customer.positions[symbol] = []
        customer.positions[symbol].append(Lot(quantity, total_cost))

    def remove_lot(self, customer_id: str, symbol: str, quantity: Decimal, total_cost: Decimal):
        customer = self.get_customer(customer_id)
        if symbol in customer.positions:
            lots = customer.positions[symbol]
            for i, lot in enumerate(lots):
                if lot.quantity == quantity and lot.total_cost == total_cost:
                    lots.pop(i)
                    return
        raise ValueError("Lot not found for removal")

    def restore_lots(self, customer_id: str, symbol: str, quantity: Decimal, total_cost: Decimal):
        # When a sell is reversed, we need to put the lots back.
        # This is complex because we don't know exactly which lots were consumed unless we stored them.
        # For now, let's just add it back as a single lot at the BEGINNING (to maintain FIFO order if possible)
        customer = self.get_customer(customer_id)
        if symbol not in customer.positions:
            customer.positions[symbol] = []
        customer.positions[symbol].insert(0, Lot(quantity, total_cost))

    def consume_lots(self, customer_id: str, symbol: str, quantity_to_sell: Decimal) -> Decimal:
        customer = self.get_customer(customer_id)
        lots = customer.positions.get(symbol, [])
        total_cost_relieved = Decimal("0.00")
        remaining_to_sell = quantity_to_sell
        
        # FIFO means delivery order (the order in the list)
        idx = 0
        while remaining_to_sell > 0 and idx < len(lots):
            lot = lots[idx]
            if lot.quantity <= remaining_to_sell:
                total_cost_relieved += lot.total_cost
                remaining_to_sell -= lot.quantity
                lots.pop(idx)
            else:
                # Partial lot consumption
                # round(lot_total * sold_qty / lot_qty)
                cost_relieved = round_cent(lot.total_cost * remaining_to_sell / lot.quantity)
                total_cost_relieved += cost_relieved
                lot.total_cost -= cost_relieved
                lot.quantity -= remaining_to_sell
                remaining_to_sell = Decimal("0.00")
                # idx stays the same
        
        if remaining_to_sell > 0:
            raise ValueError(f"Oversell: {remaining_to_sell} remaining for {symbol}")
        
        return total_cost_relieved

    def format_decimal(self, d: Decimal) -> str:
        # Spec says "plain decimal strings". normalize() can lead to scientific notation for large/small numbers.
        # "{:f}".format(d) avoids scientific notation but might include many trailing zeros if not careful.
        # But for cent accuracy, we usually want 2 decimal places for money and up to 6 for quantities.
        # normalize() removes trailing zeros.
        # To avoid scientific notation we can use:
        s = "{:f}".format(d.normalize())
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        if s == "-0": s = "0"
        if not s: s = "0"
        return s

    def get_trial_balance(self) -> Dict[str, str]:
        # Return all accounts ever posted to
        return {acc: self.format_decimal(bal) for acc, bal in self.balances.items()}

    def get_as_of_state(self, event_id: str, checkpoint_id: str) -> dict:
        # To support as-of queries accurately, we would need to store the state after every event
        # or replay from the beginning up to the target event.
        # Since we have the history of events and their legs in EventProcessor, 
        # but LedgerEngine only sees legs.
        # A simple way for this assignment is to keep snapshots or a journal.
        if hasattr(self, "snapshots") and event_id in self.snapshots:
            state = self.snapshots[event_id]
            state["checkpoint_id"] = checkpoint_id
            return state
        return self.get_checkpoint_state(checkpoint_id)

    def take_snapshot(self, event_id: str):
        if not hasattr(self, "snapshots"):
            self.snapshots = {}
        # Deep copy the current state
        import copy
        self.snapshots[event_id] = copy.deepcopy(self.get_checkpoint_state(""))

    def get_checkpoint_state(self, checkpoint_id: str) -> dict:
        customers_state = {}
        for cid, book in self.customers.items():
            positions = {}
            for sym, lots in book.positions.items():
                qty = sum(l.quantity for l in lots)
                cost = sum(l.total_cost for l in lots)
                if qty > 0:
                    positions[sym] = {
                        "quantity": self.format_decimal(qty),
                        "cost_basis": self.format_decimal(cost)
                    }
            customers_state[cid] = {
                "wallet_cash": self.format_decimal(book.wallet_cash),
                "cash_hold": self.format_decimal(book.cash_hold),
                "positions": positions
            }
        
        return {
            "checkpoint_id": checkpoint_id,
            "trial_balance": self.get_trial_balance(),
            "customers": customers_state,
            "open_order_routes": self.open_orders
        }
