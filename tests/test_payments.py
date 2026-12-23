import unittest
from unittest.mock import patch

from src.core.config import load_config
from src.payments.wallet import (
    check_payments,
    format_payout_line,
    get_eth_balance,
    get_usdc_balance,
    is_valid_address,
)
from src.storage.state import StateStore


class PaymentTests(unittest.TestCase):
    def setUp(self):
        self.config = load_config("config/config.example.toml")
        self.config["payments"]["monitor_networks"] = ["ethereum"]
        self.wallet = "0x336B69ce5708b83c388F9d41F1D2fA8CEB409551"

    def test_wallet_valid_and_in_config(self):
        self.assertTrue(is_valid_address(self.wallet))
        self.assertFalse(is_valid_address("0x123"))
        self.assertEqual(self.config["payments"]["wallet_address"], self.wallet)

    def test_payout_line_contains_address(self):
        line = format_payout_line(self.config)
        self.assertIn(self.wallet, line)
        self.assertIn("Payout address", line)

    def test_payout_line_disabled(self):
        self.config["payments"]["enabled"] = False
        self.assertEqual(format_payout_line(self.config), "")

    def test_eth_balance_parsing(self):
        with patch("src.payments.wallet._rpc_call", return_value=hex(2 * 10**18)):
            bal = get_eth_balance(self.wallet)
        self.assertAlmostEqual(bal, 2.0)

    def test_usdc_balance_parsing(self):
        with patch("src.payments.wallet._rpc_call", return_value=hex(25 * 10**6)):
            bal = get_usdc_balance(self.wallet, "ethereum")
        self.assertAlmostEqual(bal, 25.0)

    def test_check_payments_detects_increase_and_alerts(self):
        state = StateStore(path=__import__("pathlib").Path("/tmp/unused-pay-state.json"))
        state.data["payments"] = {self.wallet: {"eth": 1.0, "usdc": 0.0}}
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=1.5),
            patch("src.payments.wallet.get_usdc_balance", return_value=0.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=0.0),
            patch("src.payments.wallet._notify") as notify,
        ):
            res = check_payments(self.config, state)
        self.assertTrue(res["checked"])
        self.assertEqual(len(res["new_payments"]), 1)
        self.assertIn("+0.500000 ETH", res["new_payments"][0])
        self.assertTrue(notify.called)
        self.assertEqual(state.data["payments"][self.wallet]["eth"], 1.5)

    def test_check_payments_no_alert_when_unchanged(self):
        state = StateStore(path=__import__("pathlib").Path("/tmp/unused-pay-state.json"))
        state.data["payments"] = {self.wallet: {"eth": 2.0, "usdc": 10.0}}
        with (
            patch("src.payments.wallet.get_eth_balance", return_value=2.0),
            patch("src.payments.wallet.get_usdc_balance", return_value=10.0),
            patch("src.payments.wallet.get_usdt_balance", return_value=0.0),
            patch("src.payments.wallet._notify") as notify,
        ):
            res = check_payments(self.config, state)
        self.assertEqual(res["new_payments"], [])
        self.assertFalse(notify.called)


if __name__ == "__main__":
    unittest.main()
