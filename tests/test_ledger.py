import unittest
from decimal import Decimal
from ledger.engine import LedgerEngine
from ledger.processor import EventProcessor

class TestLedgerAccounting(unittest.TestCase):
    def setUp(self):
        self.engine = LedgerEngine()
        self.processor = EventProcessor(self.engine)

    def test_deposit(self):
        event = {
            "event_id": "evt_1",
            "type": "deposit",
            "payload": {"customer_id": "CUST-1", "amount": "1000.00"},
            "offset": 1
        }
        legs = self.processor.process_event(event)
        self.assertEqual(len(legs), 2)
        self.assertEqual(self.engine.get_customer("CUST-1").wallet_cash, Decimal("1000.00"))
        self.assertEqual(self.engine.balances["1100"], Decimal("1000.00"))
        self.assertEqual(self.engine.balances["2010"], Decimal("-1000.00"))

    def test_buy_order_fill(self):
        # Deposit first
        self.processor.process_event({
            "event_id": "d1", "type": "deposit", "offset": 0,
            "payload": {"customer_id": "CUST-1", "amount": "10000.00"}
        })
        
        # Order Placed
        self.processor.process_event({
            "event_id": "p1", "type": "order_placed", "offset": 1,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "10", "limit_price": "150.00",
                "asset_class": "equity", "est_charges": "5.00"
            }
        })
        
        # Order Filled (BRK-A: 20 bps brokerage, 4 bps custody, 8 bps reg, 9 bps brk_cost, 2 bps cust_cost, 0.35 ticket)
        # Principal = 1500.00
        # b = max(1.00, 1500 * 0.0020) = 3.00
        # c = 1500 * 0.0004 = 0.60
        # r = 1500 * 0.0008 = 1.20
        # bc = 1500 * 0.0009 + 0.35 = 1.35 + 0.35 = 1.70
        # cc = 1500 * 0.0002 = 0.30
        # Revenue = 3.60, Cost = 2.00, Partner share (rate 0.5) = 0.5 * (3.60 - 2.00) = 0.80
        
        event = {
            "event_id": "f1", "type": "order_filled", "offset": 2,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "10", "price": "150.00",
                "principal": "1500.00", "asset_class": "equity", "broker": "BRK-A",
                "partner_rate": "0.5", "trade_id": "tr_1"
            }
        }
        legs = self.processor.process_event(event)
        
        # Total charge to customer: 1500 + 3.00 + 0.60 + 1.20 = 1504.80
        self.assertEqual(self.engine.get_customer("CUST-1").wallet_cash, Decimal("10000.00") - Decimal("1504.80"))
        self.assertEqual(len(self.engine.get_customer("CUST-1").positions["AAPL"]), 1)
        self.assertEqual(self.engine.get_customer("CUST-1").positions["AAPL"][0].total_cost, Decimal("1500.00"))

    def test_fifo_sell(self):
        # 2 buys
        self.engine.add_lot("CUST-1", "AAPL", Decimal("10"), Decimal("1000.00")) # Lot 1: 10 @ 100
        self.engine.add_lot("CUST-1", "AAPL", Decimal("10"), Decimal("1100.00")) # Lot 2: 10 @ 110
        
        # Sell 15
        cost_basis = self.engine.consume_lots("CUST-1", "AAPL", Decimal("15"))
        # Lot 1 (10) = 1000.00
        # Lot 2 (5) = round(1100 * 5 / 10) = 550.00
        # Total = 1550.00
        self.assertEqual(cost_basis, Decimal("1550.00"))
        
        # Check remaining lot
        customer = self.engine.get_customer("CUST-1")
        self.assertEqual(len(customer.positions["AAPL"]), 1)
        self.assertEqual(customer.positions["AAPL"][0].quantity, Decimal("5"))
        self.assertEqual(customer.positions["AAPL"][0].total_cost, Decimal("550.00"))

    def test_reversal(self):
        # Buy lot
        self.processor.process_event({
            "event_id": "b1", "type": "order_filled", "offset": 1,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "10", "price": "150.00",
                "principal": "1500.00", "asset_class": "equity", "broker": "BRK-A",
                "partner_rate": "0.5", "trade_id": "tr_1"
            }
        })
        self.assertEqual(self.engine.get_position_quantity("CUST-1", "AAPL"), Decimal("10"))
        
        # Reverse buy
        self.processor.process_event({
            "event_id": "rev1", "type": "reversal", "offset": 2,
            "payload": {"reverses_event_id": "b1"}
        })
        self.assertEqual(self.engine.get_position_quantity("CUST-1", "AAPL"), Decimal("0"))
        # Check trial balance is zeroed for revenue/expense/etc (ignoring the asset/liability which were posted)
        # Actually it should be fully zeroed if we started from zero.
        # But we didn't start from zero in this test because setUp is fresh.
        # Let's check a specific revenue account
        self.assertEqual(self.engine.balances["4000"], Decimal("0.00"))

    def test_fx_defect(self):
        # Good fx_deposit
        legs = self.processor.process_event({
            "event_id": "fx1", "type": "fx_deposit", "offset": 1,
            "payload": {
                "customer_id": "CUST-1", "amount_foreign": "100.00", "currency": "EUR",
                "market_rate": "1.10", "customer_rate": "1.08",
                "usd_at_market_rate": "110.00", "usd_at_customer_rate": "108.00"
            }
        })
        self.assertEqual(len(legs), 3)
        self.assertIn("fx1", self.processor.processed_events)

        # Bad fx_deposit (defect)
        legs2 = self.processor.process_event({
            "event_id": "fx2", "type": "fx_deposit", "offset": 2,
            "payload": {
                "customer_id": "CUST-1", "amount_foreign": "100.00", "currency": "EUR",
                "market_rate": "1.10", "customer_rate": "1.12",
                "usd_at_market_rate": "110.00", "usd_at_customer_rate": "112.00"
            }
        })
        self.assertEqual(len(legs2), 0)
        self.assertIn("fx2", self.processor.rejections)

    def test_as_of_snapshot(self):
        self.processor.process_event({
            "event_id": "e1", "type": "deposit", "offset": 1,
            "payload": {"customer_id": "CUST-1", "amount": "1000.00"}
        })
        self.processor.process_event({
            "event_id": "e2", "type": "deposit", "offset": 2,
            "payload": {"customer_id": "CUST-1", "amount": "500.00"}
        })
        
        state_e1 = self.engine.get_as_of_state("e1", "cp1")
        self.assertEqual(state_e1["customers"]["CUST-1"]["wallet_cash"], "1000")
        
        state_e2 = self.engine.get_as_of_state("e2", "cp2")
        self.assertEqual(state_e2["customers"]["CUST-1"]["wallet_cash"], "1500")

    def test_partial_hold_release(self):
        # Place order
        self.processor.process_event({
            "event_id": "p1", "type": "order_placed", "offset": 1,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "10", "limit_price": "100.00",
                "asset_class": "equity", "est_charges": "10.00"
            }
        })
        # Hold should be 10*100 + 10 = 1010.00
        self.assertEqual(self.engine.get_customer("CUST-1").cash_hold, Decimal("1010.00"))
        
        # Partial fill 4
        self.processor.process_event({
            "event_id": "f1", "type": "order_partially_filled", "offset": 2,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "4", "price": "100.00",
                "principal": "400.00", "asset_class": "equity", "broker": "BRK-A",
                "partner_rate": "0.5", "trade_id": "tr_1"
            }
        })
        # Proportional release: 1010 * 4 / 10 = 404.00
        # Remaining hold: 1010 - 404 = 606.00
        self.assertEqual(self.engine.get_customer("CUST-1").cash_hold, Decimal("606.00"))
        
        # Final fill 6
        self.processor.process_event({
            "event_id": "f2", "type": "order_filled", "offset": 3,
            "payload": {
                "order_id": "ord_1", "customer_id": "CUST-1", "side": "buy",
                "symbol": "AAPL", "quantity": "6", "price": "100.00",
                "principal": "600.00", "asset_class": "equity", "broker": "BRK-A",
                "partner_rate": "0.5", "trade_id": "tr_2"
            }
        })
        # Final fill releases whatever remains
        self.assertEqual(self.engine.get_customer("CUST-1").cash_hold, Decimal("0.00"))

if __name__ == "__main__":
    unittest.main()
