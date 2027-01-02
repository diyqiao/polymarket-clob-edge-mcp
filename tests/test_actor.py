from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import engine, main as actor_main


class TestPolymarketClobEdgeMcp(unittest.TestCase):
    def test_normalize_book_sorts_inverted_clob_sides(self) -> None:
        raw = {
            "asset_id": "tok1",
            "bids": [{"price": "0.01", "size": "100"}, {"price": "0.52", "size": "50"}, {"price": "0.49", "size": "80"}],
            "asks": [{"price": "0.99", "size": "100"}, {"price": "0.55", "size": "40"}, {"price": "0.60", "size": "70"}],
        }
        norm = engine.normalize_book(raw)
        self.assertEqual(norm["best_bid"], 0.52)
        self.assertEqual(norm["best_ask"], 0.55)
        self.assertAlmostEqual(norm["midpoint"], 0.535, places=4)
        self.assertAlmostEqual(norm["spread"], 0.03, places=4)

    def test_simulate_buy_fill_and_fee(self) -> None:
        asks = [(0.50, 100.0), (0.55, 200.0)]
        sim = engine.simulate_buy_fill(asks, 105.0)
        self.assertTrue(sim["fully_filled"])
        self.assertAlmostEqual(sim["filled_shares"], 200.0, places=3)
        self.assertAlmostEqual(sim["vwap_price"], 0.525, places=4)
        self.assertEqual(sim["levels_used"], 2)
        self.assertAlmostEqual(engine.estimate_taker_fee_per_share(0.50, 100, True), 0.0025, places=6)
        self.assertEqual(engine.estimate_taker_fee_per_share(0.50, 100, False), 0.0)

    def test_scan_polymarket_clob_gamma_fallback_on_403(self) -> None:
        fake_markets = [{
            "question": "Will BTC hit 150k?",
            "slug": "btc-150k",
            "volume24hr": 50000,
            "liquidity": 120000,
            "clobTokenIds": '["yes1","no1"]',
            "bestBid": 0.44,
            "bestAsk": 0.46,
            "rewardsMinSize": 25,
            "rewardsMaxSpread": 0.03,
            "endDate": "2027-12-31T00:00:00Z",
        }]
        with patch.object(engine, "_http_json", side_effect=[fake_markets, RuntimeError("HTTP 403")]):
            res = engine.scan_polymarket_clob(min_volume_24h=1000, max_results=5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["clob_status"], "fallback_gamma")
        self.assertEqual(res["markets"][0]["book_source"], "gamma_fallback")
        self.assertAlmostEqual(res["markets"][0]["midpoint"], 0.45, places=4)

    def test_analyze_market_edge_kelly(self) -> None:
        fake_raw = [{"question": "Test?", "slug": "test-q", "clobTokenIds": '["tid1","tid2"]'}]
        fake_book = {"asset_id": "tid1", "bids": [{"price": "0.40", "size": "500"}], "asks": [{"price": "0.42", "size": "500"}]}
        def _fake(url: str, **kwargs):
            if "gamma-api" in url:
                return fake_raw
            if "/book?" in url:
                return fake_book
            return {"base_fee": 0}
        with patch.object(engine, "_http_json", side_effect=_fake):
            res = engine.analyze_market_edge(market_query="test-q", notional_usd=84.0, fair_prob=0.55)
        self.assertEqual(res["book_source"], "clob_live")
        self.assertAlmostEqual(res["edge"]["net_ev_per_share"], 0.13, places=4)
        self.assertGreater(res["edge"]["kelly_fraction_quarter"], 0.05)

    def test_scan_rewards_safety_and_negrisk(self) -> None:
        fake_samp = {"data": [{
            "question": "Balanced Market",
            "market_slug": "bal-1",
            "neg_risk": False,
            "tokens": [{"price": 0.50}],
            "rewards": {"max_spread": 0.04, "min_size": 50, "rates": [{"rewards_daily_rate": 30}]},
        }]}
        with patch.object(engine, "_http_json", return_value=fake_samp):
            rw = engine.scan_rewards_safety(min_daily_rate=10, max_results=5)
        self.assertEqual(rw["source"], "clob_sampling")
        self.assertEqual(rw["markets"][0]["daily_rate_usd"], 30.0)

        fake_events = [{
            "title": "3-Way Race",
            "slug": "race-3",
            "negRisk": True,
            "volume24hr": 25000,
            "markets": [
                {"closed": False, "clobTokenIds": '["a"]', "bestBid": 0.28, "bestAsk": 0.30},
                {"closed": False, "clobTokenIds": '["b"]', "bestBid": 0.29, "bestAsk": 0.31},
                {"closed": False, "clobTokenIds": '["c"]', "bestBid": 0.30, "bestAsk": 0.32},
            ],
        }]
        with patch.object(engine, "_http_json", return_value=fake_events), \
             patch.object(engine, "_fetch_books_batch", return_value=({}, "blocked")):
            nr = engine.scan_negrisk_arb(min_edge_bps=100, max_results=5)
        self.assertEqual(nr["matched_count"], 1)
        self.assertEqual(nr["opportunities"][0]["direction"], "BUY_ALL_YES")
        self.assertAlmostEqual(nr["opportunities"][0]["net_edge_bps"], 670.0, places=1)

    def test_mcp_http_server_and_ppe_payload(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), actor_main.make_handler())
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            health = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5).read().decode())
            self.assertTrue(health["ok"])
            self.assertEqual(len(health["tools"]), 4)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            tools = json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
            self.assertEqual(len(tools["result"]["tools"]), 4)
        finally:
            srv.shutdown()
            srv.server_close()
        with self.assertRaises(ValueError):
            engine._resolve_proxy("http://127.0.0.1:7907")
        self.assertEqual(actor_main.TOOL_TO_EVENT["scan_negrisk_arb"], "scan-negrisk-arb")


class TestDirectoryHandshake(unittest.TestCase):
    def test_public_metadata_without_charging(self):
        with patch.object(actor_main, "_charge_ppe_event") as charge:
            for requested, expected in (("2024-11-05", "2024-11-05"),
                                        ("2025-03-26", "2025-03-26"),
                                        ("2025-06-18", "2025-06-18"),
                                        ("2025-11-25", "2025-11-25"),
                                        ("unknown", "2025-11-25")):
                reply = actor_main.handle_jsonrpc({
                    "jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {"protocolVersion": requested},
                })
                self.assertEqual(reply["result"]["protocolVersion"], expected)
                self.assertEqual(reply["id"], 0)
            self.assertEqual(actor_main.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            )["result"], {})
            charge.assert_not_called()

    def test_http_notification_and_get(self):
        from http.client import HTTPConnection

        with ThreadingHTTPServer(("127.0.0.1", 0), actor_main.make_handler()) as server:
            worker = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
            worker.start()
            try:
                conn = HTTPConnection(*server.server_address, timeout=3)
                self.addCleanup(conn.close)
                conn.request("POST", "/mcp", json.dumps({
                    "jsonrpc": "2.0", "method": "notifications/initialized"
                }), {"Content-Type": "application/json"})
                result = conn.getresponse()
                self.assertEqual((result.status, result.read()), (202, b""))
                conn.request("GET", "/mcp", headers={"Accept": "text/event-stream"})
                result = conn.getresponse()
                self.assertEqual(result.status, 405)
                self.assertEqual(result.getheader("Allow"), "POST")
                result.read()
            finally:
                server.shutdown()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
