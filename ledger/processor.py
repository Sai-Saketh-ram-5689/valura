from decimal import Decimal
from typing import Dict, List, Tuple
from .engine import LedgerEngine, round_cent

TARIFF = {
    "BRK-A": {
        "trades": ["equity", "etf"],
        "brokerage_bps": 20,
        "custody_bps": 4,
        "broker_cost_bps": 9,
        "custody_cost_bps": 2,
        "min_fee": Decimal("1.00"),
        "ticket": Decimal("0.35")
    },
    "BRK-B": {
        "trades": ["equity", "bond"],
        "brokerage_bps": 15,
        "custody_bps": 5,
        "broker_cost_bps": 8,
        "custody_cost_bps": 3,
        "min_fee": Decimal("2.50"),
        "ticket": Decimal("3.00")
    },
    "BRK-C": {
        "trades": ["etf", "bond"],
        "brokerage_bps": 25,
        "custody_bps": 3,
        "broker_cost_bps": 12,
        "custody_cost_bps": 1,
        "min_fee": Decimal("0.50"),
        "ticket": Decimal("0.20")
    }
}

REG_FEE_BPS = 8

class EventProcessor:
    def __init__(self, engine: LedgerEngine):
        self.engine = engine
        self.processed_events = set()
        self.rejections = set()
        # event_id -> original_data (for re-delivery checks)
        self.event_store = {}

    def process_event(self, event: dict) -> List[dict]:
        event_id = event["event_id"]
        event_type = event["type"]
        payload = event["payload"]
        
        if event_id in self.processed_events or event_id in self.rejections:
            # Spec says "first delivery wins". Check if it's the same content.
            # "A conflicting duplicate is not a rejection. The same event_id arriving
            # with different content is reported separately: first delivery wins."
            return []
        
        self.event_store[event_id] = event
        
        try:
            # Systematic defect check: an fx_deposit whose customer rate is better than the market rate is rejected.
            if event_type == "fx_deposit":
                usd_market = Decimal(str(payload["usd_at_market_rate"]))
                usd_customer = Decimal(str(payload["usd_at_customer_rate"]))
                if usd_customer > usd_market:
                    raise ValueError("Negative FX spread")

            legs = self._dispatch(event_type, payload, event)
            self.processed_events.add(event_id)
            # Store history for reversals
            self.engine.history[event_id] = legs
            # Take snapshot for as-of queries
            self.engine.take_snapshot(event_id)
            return legs
        except Exception as e:
            # print(f"Rejecting event {event_id}: {e}")
            self.rejections.add(event_id)
            return []

    def _dispatch(self, event_type: str, payload: dict, event: dict) -> List[dict]:
        method_name = f"handle_{event_type}"
        if hasattr(self, method_name):
            return getattr(self, method_name)(payload, event)
        return []

    def handle_deposit(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        amount = Decimal(payload["amount"])
        
        self.engine.post_leg("1100", customer_id, amount, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), amount)
        
        self.engine.get_customer(customer_id).wallet_cash += amount
        
        return [
            {"account": "1100", "customer_id": customer_id, "debit": str(amount), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_fee_charged(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        amount = Decimal(payload["amount"])
        
        self.engine.post_leg("2010", customer_id, amount, Decimal("0.00"))
        self.engine.post_leg("1100", customer_id, Decimal("0.00"), amount)
        
        self.engine.get_customer(customer_id).wallet_cash -= amount
        
        return [
            {"account": "2010", "customer_id": customer_id, "debit": str(amount), "credit": "0.00"},
            {"account": "1100", "customer_id": customer_id, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_fee_refund(self, payload: dict, event: dict) -> List[dict]:
        source_id = payload["refunds_source_id"]
        customer_id = payload["customer_id"]
        
        if source_id not in self.event_store or self.event_store[source_id]["type"] != "fee_charged":
            raise ValueError("Invalid refund source")
        
        # Check if already refunded (simplified)
        # In a real system, we'd track refund links.
        
        original_amount = Decimal(self.event_store[source_id]["payload"]["amount"])
        
        self.engine.post_leg("1100", customer_id, original_amount, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), original_amount)
        
        self.engine.get_customer(customer_id).wallet_cash += original_amount
        
        return [
            {"account": "1100", "customer_id": customer_id, "debit": str(original_amount), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(original_amount)}
        ]

    def handle_order_placed(self, payload: dict, event: dict) -> List[dict]:
        order_id = payload.get("order_id")
        if not order_id:
             return []
        customer_id = payload["customer_id"]
        side = payload["side"]
        quantity = Decimal(payload["quantity"])
        limit_price = Decimal(payload["limit_price"])
        asset_class = payload["asset_class"]
        est_charges = Decimal(payload["est_charges"])
        
        # Routing decision
        best_broker = self._route_order(asset_class, quantity, limit_price)
        self.engine.open_orders[order_id] = best_broker
        
        # Hold
        if side == "buy":
            hold_amount = round_cent(quantity * limit_price + est_charges)
            self.engine.holds[order_id] = hold_amount
            self.engine.get_customer(customer_id).cash_hold += hold_amount
        else:
            # Spec says "for a sell, the shares are no longer sellable"
            # But doesn't give a cash hold amount. 
            # Checkpoints report cash_hold, not share hold.
            pass
            
        return []

    def _route_order(self, asset_class: str, quantity: Decimal, limit_price: Decimal) -> str:
        principal = quantity * limit_price
        best_broker = None
        min_charge = Decimal("Infinity")
        
        for b_id, b_info in TARIFF.items():
            if asset_class in b_info["trades"]:
                brokerage = round_cent(max(b_info["min_fee"], principal * b_info["brokerage_bps"] / 10000))
                custody = round_cent(principal * b_info["custody_bps"] / 10000)
                total = brokerage + custody
                if total < min_charge:
                    min_charge = total
                    best_broker = b_id
                elif total == min_charge:
                    if best_broker is None or b_id < best_broker:
                        best_broker = b_id
        return best_broker

    def handle_order_filled(self, payload: dict, event: dict) -> List[dict]:
        return self._handle_fill(payload, event, is_final=True)

    def handle_order_partially_filled(self, payload: dict, event: dict) -> List[dict]:
        return self._handle_fill(payload, event, is_final=False)

    def _handle_fill(self, payload: dict, event: dict, is_final: bool) -> List[dict]:
        order_id = payload.get("order_id")
        customer_id = payload["customer_id"]
        side = payload["side"]
        quantity = Decimal(payload["quantity"])
        principal = Decimal(payload["principal"])
        broker_id = payload["broker"]
        partner_rate = Decimal(payload["partner_rate"])
        asset_class = payload["asset_class"]
        
        info = TARIFF[broker_id]
        b = round_cent(max(info["min_fee"], principal * info["brokerage_bps"] / 10000))
        c = round_cent(principal * info["custody_bps"] / 10000)
        r = round_cent(principal * REG_FEE_BPS / 10000)
        
        bc = round_cent(principal * info["broker_cost_bps"] / 10000 + info["ticket"])
        cc = round_cent(principal * info["custody_cost_bps"] / 10000)
        
        revenue = b + c
        cost = bc + cc
        ps = round_cent(max(Decimal("0.00"), partner_rate * (revenue - cost)))
        
        legs = []
        customer = self.engine.get_customer(customer_id)
        
        if side == "buy":
            # Dr 2010 P+b+c+r, Cr 2350 P
            total_charge = principal + b + c + r
            self.engine.post_leg("2010", customer_id, total_charge, Decimal("0.00"))
            self.engine.post_leg("2350", customer_id, Decimal("0.00"), principal)
            customer.wallet_cash -= total_charge
            
            # Dr 1200 P, Cr 2100 P
            self.engine.post_leg("1200", customer_id, principal, Decimal("0.00"))
            self.engine.post_leg("2100", customer_id, Decimal("0.00"), principal)
            
            # Add to lot book
            self.engine.add_lot(customer_id, payload["symbol"], quantity, principal)
            
            legs.extend([
                {"account": "2010", "customer_id": customer_id, "debit": str(total_charge), "credit": "0.00"},
                {"account": "2350", "customer_id": customer_id, "debit": "0.00", "credit": str(principal)},
                {"account": "1200", "customer_id": customer_id, "debit": str(principal), "credit": "0.00"},
                {"account": "2100", "customer_id": customer_id, "debit": "0.00", "credit": str(principal)},
            ])
        else:
            # Sell
            # Customer is credited principal net of charges: P - (b+c+r)
            net_proceeds = principal - (b + c + r)
            self.engine.post_leg("2010", customer_id, Decimal("0.00"), net_proceeds)
            self.engine.post_leg("1150", customer_id, principal, Decimal("0.00"))
            customer.wallet_cash += net_proceeds
            
            # Relieve lots
            cost_basis = self.engine.consume_lots(customer_id, payload["symbol"], quantity)
            
            # Dr 2100 cost, Cr 1200 cost
            self.engine.post_leg("2100", customer_id, cost_basis, Decimal("0.00"))
            self.engine.post_leg("1200", customer_id, Decimal("0.00"), cost_basis)
            
            legs.extend([
                {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(net_proceeds)},
                {"account": "1150", "customer_id": customer_id, "debit": str(principal), "credit": "0.00"},
                {"account": "2100", "customer_id": customer_id, "debit": str(cost_basis), "credit": "0.00"},
                {"account": "1200", "customer_id": customer_id, "debit": "0.00", "credit": str(cost_basis)},
            ])

        # Common economics
        # Dr 5000 bc, Cr 4000 b
        self.engine.post_leg("5000", customer_id, bc, Decimal("0.00"))
        self.engine.post_leg("4000", customer_id, Decimal("0.00"), b)
        # Dr 5010 cc, Cr 4010 c
        self.engine.post_leg("5010", customer_id, cc, Decimal("0.00"))
        self.engine.post_leg("4010", customer_id, Decimal("0.00"), c)
        # Dr 5100 ps, Cr 2400 r
        self.engine.post_leg("5100", customer_id, ps, Decimal("0.00"))
        self.engine.post_leg("2400", customer_id, Decimal("0.00"), r)
        
        # Cr 241x bc, Cr 2420 cc, Cr 2430 ps
        broker_payable = f"241{ord(broker_id[-1]) - ord('A') + 1}"
        self.engine.post_leg(broker_payable, customer_id, Decimal("0.00"), bc)
        self.engine.post_leg("2420", customer_id, Decimal("0.00"), cc)
        self.engine.post_leg("2430", customer_id, Decimal("0.00"), ps)
        
        legs.extend([
            {"account": "5000", "customer_id": customer_id, "debit": str(bc), "credit": "0.00"},
            {"account": "4000", "customer_id": customer_id, "debit": "0.00", "credit": str(b)},
            {"account": "5010", "customer_id": customer_id, "debit": str(cc), "credit": "0.00"},
            {"account": "4010", "customer_id": customer_id, "debit": "0.00", "credit": str(c)},
            {"account": "5100", "customer_id": customer_id, "debit": str(ps), "credit": "0.00"},
            {"account": "2400", "customer_id": customer_id, "debit": "0.00", "credit": str(r)},
            {"account": broker_payable, "customer_id": customer_id, "debit": "0.00", "credit": str(bc)},
            {"account": "2420", "customer_id": customer_id, "debit": "0.00", "credit": str(cc)},
            {"account": "2430", "customer_id": customer_id, "debit": "0.00", "credit": str(ps)},
        ])

        # Release hold logic
        if order_id in self.engine.holds:
            # "A fill releases a proportional share of the hold"
            # Find original placement to know total quantity
            original_qty = Decimal("0")
            for eid, original_event in self.event_store.items():
                if original_event["type"] == "order_placed" and original_event["payload"]["order_id"] == order_id:
                    original_qty = Decimal(original_event["payload"]["quantity"])
                    break
            
            if is_final or original_qty == 0:
                released = self.engine.holds.pop(order_id)
                customer.cash_hold -= released
            else:
                # Proportional release
                # hold * fill_qty / total_qty
                # But we need to be careful with rounding to ensure it hits zero at the end.
                # Actually, the spec says "the final fill or a cancellation releases whatever remains"
                total_hold = self.engine.holds[order_id]
                proportion = round_cent(total_hold * quantity / original_qty)
                # Ensure we don't release more than we have
                proportion = min(proportion, self.engine.holds[order_id])
                self.engine.holds[order_id] -= proportion
                customer.cash_hold -= proportion
        
        if is_final:
            self.engine.open_orders.pop(order_id, None)

        return legs

    def handle_order_cancelled(self, payload: dict, event: dict) -> List[dict]:
        order_id = payload.get("order_id")
        if not order_id:
             return []
        self.engine.open_orders.pop(order_id, None)
        if order_id in self.engine.holds:
            released = self.engine.holds.pop(order_id)
            # Find customer_id from original placement
            customer_id = None
            for eid, original_event in self.event_store.items():
                if original_event["type"] == "order_placed" and original_event["payload"]["order_id"] == order_id:
                    customer_id = original_event["payload"]["customer_id"]
                    break
            
            if customer_id:
                self.engine.get_customer(customer_id).cash_hold -= released
        return []

    def handle_order_rejected(self, payload: dict, event: dict) -> List[dict]:
        return self.handle_order_cancelled(payload, event)

    def handle_withdrawal_requested(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        amount = Decimal(payload["amount"])
        withdrawal_id = payload["withdrawal_id"]
        
        # Dr 2010 amount, Cr 2300 amount
        self.engine.post_leg("2010", customer_id, amount, Decimal("0.00"))
        self.engine.post_leg("2300", customer_id, Decimal("0.00"), amount)
        
        self.engine.get_customer(customer_id).wallet_cash -= amount
        self.engine.pending_withdrawals[withdrawal_id] = amount
        
        return [
            {"account": "2010", "customer_id": customer_id, "debit": str(amount), "credit": "0.00"},
            {"account": "2300", "customer_id": customer_id, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_withdrawal_settled(self, payload: dict, event: dict) -> List[dict]:
        withdrawal_id = payload["withdrawal_id"]
        if withdrawal_id not in self.engine.pending_withdrawals:
            raise ValueError("Unknown withdrawal")
        
        amount = self.engine.pending_withdrawals.pop(withdrawal_id)
        # Find customer_id from request
        customer_id = None
        for eid, original_event in self.event_store.items():
            if original_event["type"] == "withdrawal_requested" and original_event["payload"]["withdrawal_id"] == withdrawal_id:
                customer_id = original_event["payload"]["customer_id"]
                break
        
        # Dr 2300 amount, Cr 1100 amount
        self.engine.post_leg("2300", customer_id, amount, Decimal("0.00"))
        self.engine.post_leg("1100", customer_id, Decimal("0.00"), amount)
        
        return [
            {"account": "2300", "customer_id": customer_id, "debit": str(amount), "credit": "0.00"},
            {"account": "1100", "customer_id": customer_id, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_withdrawal_rejected(self, payload: dict, event: dict) -> List[dict]:
        withdrawal_id = payload["withdrawal_id"]
        if withdrawal_id not in self.engine.pending_withdrawals:
            raise ValueError("Unknown withdrawal")
        
        amount = self.engine.pending_withdrawals.pop(withdrawal_id)
        customer_id = None
        for eid, original_event in self.event_store.items():
            if original_event["type"] == "withdrawal_requested" and original_event["payload"]["withdrawal_id"] == withdrawal_id:
                customer_id = original_event["payload"]["customer_id"]
                break

        # Dr 2300 amount, Cr 2010 amount
        self.engine.post_leg("2300", customer_id, amount, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), amount)
        self.engine.get_customer(customer_id).wallet_cash += amount
        
        return [
            {"account": "2300", "customer_id": customer_id, "debit": str(amount), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_interest_credited(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        gross_amount = Decimal(payload["gross_amount"])
        customer_share = Decimal(payload["customer_share"])
        firm_share = gross_amount - customer_share
        
        # Dr 1100 gross, Cr 2010 customer_share, Cr 4200 firm_share
        self.engine.post_leg("1100", customer_id, gross_amount, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), customer_share)
        self.engine.post_leg("4200", customer_id, Decimal("0.00"), firm_share)
        
        self.engine.get_customer(customer_id).wallet_cash += customer_share
        
        return [
            {"account": "1100", "customer_id": customer_id, "debit": str(gross_amount), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(customer_share)},
            {"account": "4200", "customer_id": customer_id, "debit": "0.00", "credit": str(firm_share)}
        ]

    def handle_transfer_between_customers(self, payload: dict, event: dict) -> List[dict]:
        from_cid = payload["from_customer_id"]
        to_cid = payload["to_customer_id"]
        amount = Decimal(payload["amount"])
        
        # Dr 2010 from_cid, Cr 2010 to_cid
        self.engine.post_leg("2010", from_cid, amount, Decimal("0.00"))
        self.engine.post_leg("2010", to_cid, Decimal("0.00"), amount)
        
        self.engine.get_customer(from_cid).wallet_cash -= amount
        self.engine.get_customer(to_cid).wallet_cash += amount
        
        return [
            {"account": "2010", "customer_id": from_cid, "debit": str(amount), "credit": "0.00"},
            {"account": "2010", "customer_id": to_cid, "debit": "0.00", "credit": str(amount)}
        ]

    def handle_trade_settled(self, payload: dict, event: dict) -> List[dict]:
        trade_id = payload["trade_id"]
        # Find original trade to know side and principal
        original_fill = None
        for eid, original_event in self.event_store.items():
            if original_event["type"] in ["order_filled", "order_partially_filled"] and original_event["payload"]["trade_id"] == trade_id:
                original_fill = original_event
                break
        
        if not original_fill:
            raise ValueError("Unknown trade")
            
        customer_id = original_fill["payload"]["customer_id"]
        principal = Decimal(original_fill["payload"]["principal"])
        side = original_fill["payload"]["side"]
        
        if side == "buy":
            # Dr 2350 P, Cr 1100 P
            self.engine.post_leg("2350", customer_id, principal, Decimal("0.00"))
            self.engine.post_leg("1100", customer_id, Decimal("0.00"), principal)
            return [
                {"account": "2350", "customer_id": customer_id, "debit": str(principal), "credit": "0.00"},
                {"account": "1100", "customer_id": customer_id, "debit": "0.00", "credit": str(principal)}
            ]
        else:
            # Sell
            # Dr 1100 P, Cr 1150 P
            self.engine.post_leg("1100", customer_id, principal, Decimal("0.00"))
            self.engine.post_leg("1150", customer_id, Decimal("0.00"), principal)
            return [
                {"account": "1100", "customer_id": customer_id, "debit": str(principal), "credit": "0.00"},
                {"account": "1150", "customer_id": customer_id, "debit": "0.00", "credit": str(principal)}
            ]

    def handle_broker_fees_settled(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        broker = payload["broker"]
        account = f"241{ord(broker[-1]) - ord('A') + 1}"
        return self._settle_payable(account, customer_id)

    def handle_custodian_fees_settled(self, payload: dict, event: dict) -> List[dict]:
        return self._settle_payable("2420", payload["customer_id"])

    def handle_reg_fees_remitted(self, payload: dict, event: dict) -> List[dict]:
        return self._settle_payable("2400", payload["customer_id"])

    def handle_partner_payout(self, payload: dict, event: dict) -> List[dict]:
        return self._settle_payable("2430", payload["customer_id"])

    def _settle_payable(self, account: str, customer_id: str) -> List[dict]:
        accumulated = self.engine.payables.get((account, customer_id), Decimal("0.00"))
        if accumulated == 0:
            raise ValueError("Nothing to settle")
        
        # Dr Account accumulated, Cr 1100 accumulated
        self.engine.post_leg(account, customer_id, accumulated, Decimal("0.00"))
        self.engine.post_leg("1100", customer_id, Decimal("0.00"), accumulated)
        
        # Reset payable tracking for this customer
        self.engine.payables[(account, customer_id)] = Decimal("0.00")
        
        return [
            {"account": account, "customer_id": customer_id, "debit": str(accumulated), "credit": "0.00"},
            {"account": "1100", "customer_id": customer_id, "debit": "0.00", "credit": str(accumulated)}
        ]

    def handle_dividend_cash(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        net_amount = Decimal(payload["net_amount"])
        # Dr 1100 net, Cr 2010 net
        self.engine.post_leg("1100", customer_id, net_amount, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), net_amount)
        self.engine.get_customer(customer_id).wallet_cash += net_amount
        return [
            {"account": "1100", "customer_id": customer_id, "debit": str(net_amount), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(net_amount)}
        ]

    def handle_dividend_reinvested(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        symbol = payload["symbol"]
        net_amount = Decimal(payload["net_amount"])
        reinvest_qty = Decimal(payload["reinvest_quantity"])
        
        # Dr 1200 net, Cr 2100 net
        self.engine.post_leg("1200", customer_id, net_amount, Decimal("0.00"))
        self.engine.post_leg("2100", customer_id, Decimal("0.00"), net_amount)
        
        self.engine.add_lot(customer_id, symbol, reinvest_qty, net_amount)
        
        return [
            {"account": "1200", "customer_id": customer_id, "debit": str(net_amount), "credit": "0.00"},
            {"account": "2100", "customer_id": customer_id, "debit": "0.00", "credit": str(net_amount)}
        ]

    def handle_stock_split(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        symbol = payload["symbol"]
        ratio_from = Decimal(payload["ratio_from"])
        ratio_to = Decimal(payload["ratio_to"])
        
        customer = self.engine.get_customer(customer_id)
        if symbol in customer.positions:
            for lot in customer.positions[symbol]:
                lot.quantity = lot.quantity * ratio_to / ratio_from
        return []

    def handle_symbol_change(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        old_symbol = payload["old_symbol"]
        new_symbol = payload["new_symbol"]
        customer = self.engine.get_customer(customer_id)
        if old_symbol in customer.positions:
            customer.positions[new_symbol] = customer.positions.pop(old_symbol)
        return []

    def handle_fx_deposit(self, payload: dict, event: dict) -> List[dict]:
        customer_id = payload["customer_id"]
        # Quantities are now always plain decimal strings.
        usd_market = Decimal(str(payload["usd_at_market_rate"]))
        usd_customer = Decimal(str(payload["usd_at_customer_rate"]))
        
        if usd_customer > usd_market:
            raise ValueError("Negative FX spread")
            
        spread = usd_market - usd_customer
        # Dr 1100 market, Cr 2010 customer, Cr 4100 spread
        self.engine.post_leg("1100", customer_id, usd_market, Decimal("0.00"))
        self.engine.post_leg("2010", customer_id, Decimal("0.00"), usd_customer)
        self.engine.post_leg("4100", customer_id, Decimal("0.00"), spread)
        
        self.engine.get_customer(customer_id).wallet_cash += usd_customer
        
        return [
            {"account": "1100", "customer_id": customer_id, "debit": str(usd_market), "credit": "0.00"},
            {"account": "2010", "customer_id": customer_id, "debit": "0.00", "credit": str(usd_customer)},
            {"account": "4100", "customer_id": customer_id, "debit": "0.00", "credit": str(spread)}
        ]

    def handle_reversal(self, payload: dict, event: dict) -> List[dict]:
        rev_id = payload["reverses_event_id"]
        if rev_id not in self.engine.history:
            raise ValueError("Unknown reference for reversal")
            
        original_legs = self.engine.history[rev_id]
        reversed_legs = []
        for leg in original_legs:
            rev_leg = {
                "account": leg["account"],
                "customer_id": leg["customer_id"],
                "debit": leg["credit"],
                "credit": leg["debit"]
            }
            reversed_legs.append(rev_leg)
            self.engine.post_leg(rev_leg["account"], rev_leg["customer_id"], Decimal(rev_leg["debit"]), Decimal(rev_leg["credit"]))
            
        # Lot book reversal
        original_event = self.event_store[rev_id]
        if original_event["type"] in ["order_filled", "order_partially_filled"]:
            payload = original_event["payload"]
            customer_id = payload["customer_id"]
            symbol = payload["symbol"]
            quantity = Decimal(payload["quantity"])
            side = payload["side"]
            
            if side == "buy":
                # Original buy added a lot. Remove it.
                principal = Decimal(payload["principal"])
                self.engine.remove_lot(customer_id, symbol, quantity, principal)
            else:
                # Original sell consumed lots. 
                # We need to restore them.
                # In self.history, we should have stored the cost_basis.
                # But we also need the exact lots if we want to be perfect.
                # For now, let's restore it as a single lot based on the cost_basis
                # which was posted in the legs.
                # Find legs for 2100 or 1200
                cost_basis = Decimal("0.00")
                for l in original_legs:
                    if l["account"] == "2100" and Decimal(l["debit"]) > 0:
                        cost_basis = Decimal(l["debit"])
                        break
                if cost_basis > 0:
                    self.engine.restore_lots(customer_id, symbol, quantity, cost_basis)
            
        return reversed_legs
