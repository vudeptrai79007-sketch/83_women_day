"""BOT GIAO DỊCH TỰ ĐỘNG (Spot) dựa trên tín hiệu Market Intel — TẤT CẢ TRONG 1 FILE.

CÁCH DÙNG:
  1. Dán API key vào file binance_key.txt (nằm cạnh file này; chạy bot 1 lần sẽ tự tạo).
     Có thể sửa thêm phần CÀI ĐẶT bên dưới (chuột phải → Open with Notepad).
  2. Lưu lại (Ctrl+S), rồi BẤM ĐÚP CHUỘT vào file này để chạy.
  3. Muốn dừng: bấm Ctrl+C trong cửa sổ đen, hoặc đóng cửa sổ.

Lần chạy đầu, bot tự cài các thư viện cần thiết (cần có mạng).
"""

# =============================================================================
#                          CÀI ĐẶT — CHỈ SỬA PHẦN NÀY
# =============================================================================
CONFIG = {
    # API key KHÔNG để ở đây — dán vào file binance_key.txt cạnh file này.

    "testnet": True,      # True = tiền ảo (Testnet). False = TIỀN THẬT
    "dry_run": True,      # True = chỉ in ra lệnh sẽ đặt. False = đặt lệnh thật trên sàn

    "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],   # các mã bot theo dõi
    "usdt_per_trade": 20,       # số USDT cho mỗi lệnh mua
    "max_open_positions": 2,    # tối đa bao nhiêu lệnh mở cùng lúc
    "max_trades_per_day": 3,    # tối đa bao nhiêu lệnh mua mỗi ngày
    "min_rr": 1.5,              # tỉ lệ lời/lỗ tối thiểu để vào lệnh
    "interval_minutes": 60,     # bao nhiêu phút quét 1 lần

    # Chỉ khi dùng TIỀN THẬT (testnet = False) mới đổi dòng này thành True
    "toi_hieu_day_la_tien_that": False,
}
# =============================================================================
#                  (Phía dưới là code của bot — không cần sửa)
# =============================================================================

import argparse
import contextlib
import hashlib
import hmac
import io
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def _ensure_packages() -> None:
    """Tự cài numpy / requests / mcp nếu máy chưa có."""
    try:
        import numpy  # noqa: F401
        import requests  # noqa: F401
        import mcp  # noqa: F401
    except ImportError:
        print("Đang cài thư viện cần thiết (chỉ lần đầu, mất 1-2 phút)...", flush=True)
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])


_ensure_packages()
import requests  # noqa: E402

KEY_PATH = ROOT / "binance_key.txt"
KEY_TEMPLATE = """# Dán API key Binance vào sau dấu = (không cần dấu ngoặc kép), rồi lưu file (Ctrl+S).
# Key Testnet lấy tại: testnet.binance.vision
# KHÔNG gửi file này cho bất kỳ ai.
API_KEY=
API_SECRET=
"""
DATA_DIR = ROOT / "data"
LOG_PATH = DATA_DIR / "bot_log.txt"
TRADES_PATH = DATA_DIR / "bot_trades.csv"
STATE_PATH = DATA_DIR / "bot_state.json"

TESTNET_URL = "https://testnet.binance.vision"
LIVE_URL = "https://api.binance.com"


# ----------------------------------------------------------------------------- tiện ích

def log(msg: str) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def record_trade(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    cols = ["time", "mode", "symbol", "action", "qty", "price", "usdt", "stop_loss", "take_profit", "note"]
    new = not TRADES_PATH.exists()
    with open(TRADES_PATH, "a", encoding="utf-8") as f:
        if new:
            f.write(",".join(cols) + "\n")
        f.write(",".join(str(row.get(c, "")).replace(",", ";") for c in cols) + "\n")


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def load_config() -> dict[str, Any]:
    cfg = dict(CONFIG)
    if not cfg["testnet"] and not cfg.get("toi_hieu_day_la_tien_that", False):
        raise SystemExit(
            "Bạn đang tắt testnet (dùng TIỀN THẬT) nhưng chưa đổi \"toi_hieu_day_la_tien_that\" thành True. Bot dừng."
        )
    return cfg


def load_keys() -> tuple[str, str]:
    """Đọc key từ binance_key.txt. Chưa có file thì tạo file mẫu."""
    if not KEY_PATH.exists():
        KEY_PATH.write_text(KEY_TEMPLATE, encoding="utf-8")
        print(f"Đã tạo file {KEY_PATH.name} — hãy mở file đó và dán API key vào.", flush=True)
        return "", ""
    vals: dict[str, str] = {}
    for line in KEY_PATH.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip().upper()] = v.strip().strip('"').strip("'").strip()
    return vals.get("API_KEY", ""), vals.get("API_SECRET", "")


def round_step(value: float, step: str) -> Decimal:
    """Làm tròn XUỐNG theo bước giá/khối lượng của sàn."""
    v, s = Decimal(str(value)), Decimal(step)
    if s == 0:
        return v
    return (v / s).to_integral_value(rounding=ROUND_DOWN) * s


def fmt(d: Decimal) -> str:
    s = format(d.normalize(), "f")
    return s


# ----------------------------------------------------------------------------- Binance

class Binance:
    def __init__(self, key: str, secret: str, testnet: bool) -> None:
        self.base = TESTNET_URL if testnet else LIVE_URL
        self.key, self.secret = key, secret.encode()
        self.sess = requests.Session()
        self.sess.headers["X-MBX-APIKEY"] = key
        self.offset_ms = 0
        self._filters: dict[str, dict[str, Any]] = {}

    def _req(self, method: str, path: str, params: dict[str, Any] | None = None, signed: bool = False) -> Any:
        params = dict(params or {})
        if signed:
            params["timestamp"] = int(time.time() * 1000) + self.offset_ms
            params["recvWindow"] = 5000
            q = urlencode(params)
            params["signature"] = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        url = self.base + path
        if method == "GET":
            r = self.sess.get(url, params=params, timeout=15)
        elif method == "POST":
            r = self.sess.post(url, params=params, timeout=15)
        else:
            r = self.sess.delete(url, params=params, timeout=15)
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            raise RuntimeError(f"Binance lỗi {r.status_code}: {data}")
        return data

    def sync_time(self) -> None:
        server = self._req("GET", "/api/v3/time")["serverTime"]
        self.offset_ms = int(server) - int(time.time() * 1000)

    def price(self, symbol: str) -> float:
        return float(self._req("GET", "/api/v3/ticker/price", {"symbol": symbol})["price"])

    def filters(self, symbol: str) -> dict[str, Any]:
        if symbol not in self._filters:
            info = self._req("GET", "/api/v3/exchangeInfo", {"symbol": symbol})["symbols"][0]
            f = {x["filterType"]: x for x in info["filters"]}
            self._filters[symbol] = {
                "base": info["baseAsset"],
                "step": f["LOT_SIZE"]["stepSize"],
                "tick": f["PRICE_FILTER"]["tickSize"],
                "min_notional": float((f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}).get("minNotional", 5)),
            }
        return self._filters[symbol]

    def balances(self) -> dict[str, float]:
        acc = self._req("GET", "/api/v3/account", signed=True)
        return {b["asset"]: float(b["free"]) for b in acc["balances"]}

    def open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return self._req("GET", "/api/v3/openOrders", {"symbol": symbol}, signed=True)

    def market_buy(self, symbol: str, usdt: float) -> dict[str, Any]:
        return self._req(
            "POST", "/api/v3/order",
            {"symbol": symbol, "side": "BUY", "type": "MARKET", "quoteOrderQty": f"{usdt:.2f}"},
            signed=True,
        )

    def market_sell(self, symbol: str, qty: str) -> dict[str, Any]:
        return self._req(
            "POST", "/api/v3/order",
            {"symbol": symbol, "side": "SELL", "type": "MARKET", "quantity": qty},
            signed=True,
        )

    def oco_sell(self, symbol: str, qty: str, tp: str, stop: str, stop_limit: str) -> dict[str, Any]:
        """Lệnh OCO bán: chốt lời (LIMIT_MAKER ở trên) + cắt lỗ (STOP_LOSS_LIMIT ở dưới)."""
        return self._req(
            "POST", "/api/v3/orderList/oco",
            {
                "symbol": symbol, "side": "SELL", "quantity": qty,
                "aboveType": "LIMIT_MAKER", "abovePrice": tp,
                "belowType": "STOP_LOSS_LIMIT", "belowStopPrice": stop,
                "belowPrice": stop_limit, "belowTimeInForce": "GTC",
            },
            signed=True,
        )


# ----------------------------------------------------------------------------- tín hiệu Market Intel

def get_signal(symbol: str) -> dict[str, Any]:
    """Chạy toàn bộ phân tích Market Intel cho 1 mã và trả về kế hoạch chính."""
    from engine.cli import cmd_scan

    args = argparse.Namespace(symbol=symbol, record=True, offline=False, skip_news_collect=False, db=None)
    with contextlib.redirect_stdout(io.StringIO()):
        res = cmd_scan(args)
    plan = (res.get("trade_plan") or {}).get("primary") or {}
    return {"plan": plan, "warnings": res.get("warnings", [])}


def explain_skip(plan: dict[str, Any], min_rr: float) -> str | None:
    """Trả về lý do KHÔNG vào lệnh, hoặc None nếu đủ điều kiện."""
    action = plan.get("action")
    s1 = plan.get("scenario_1") or {}
    if action != "ENTER":
        return f"tín hiệu là {action} ({plan.get('reason', '')}) → chưa vào"
    if s1.get("side") != "LONG":
        return "tín hiệu BÁN (SHORT) → Spot không bán khống được, bỏ qua"
    if (s1.get("rr_tp1") or 0) < min_rr:
        return f"tỉ lệ lời/lỗ {s1.get('rr_tp1')} < {min_rr} → bỏ qua"
    if (s1.get("ev_tp1") is not None) and s1["ev_tp1"] <= 0:
        return f"kỳ vọng lợi nhuận âm ({s1['ev_tp1']}) → bỏ qua"
    return None


# ----------------------------------------------------------------------------- 1 lượt chạy

def run_once(cfg: dict[str, Any], bn: Binance | None) -> None:
    mode = ("TESTNET" if cfg["testnet"] else "TIỀN THẬT") + (" / CHẠY THỬ (không đặt lệnh)" if cfg["dry_run"] else "")
    log(f"===== Bắt đầu lượt quét — chế độ: {mode} =====")

    state = load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("day") != today:
        state = {"day": today, "trades_today": 0}

    open_positions = 0
    if bn is not None:
        bn.sync_time()
        for sym in cfg["symbols"]:
            if bn.open_orders(sym):
                open_positions += 1

    for sym in cfg["symbols"]:
        try:
            sig = get_signal(sym)
        except Exception as exc:
            log(f"{sym}: lỗi khi phân tích: {exc}")
            continue
        plan = sig["plan"]
        s1 = plan.get("scenario_1") or {}
        log(f"{sym}: khung {plan.get('timeframe')}, xu hướng '{plan.get('regime')}', hành động {plan.get('action')}")

        reason = explain_skip(plan, cfg["min_rr"])
        if reason:
            log(f"{sym}: {reason}")
            continue
        if state["trades_today"] >= cfg["max_trades_per_day"]:
            log(f"{sym}: đã đạt giới hạn {cfg['max_trades_per_day']} lệnh/ngày → bỏ qua")
            continue
        if open_positions >= cfg["max_open_positions"]:
            log(f"{sym}: đã có {open_positions} lệnh đang mở (tối đa {cfg['max_open_positions']}) → bỏ qua")
            continue

        sl, tp = float(s1["stop_loss"]), float(s1["tp1"])
        usdt = float(cfg["usdt_per_trade"])

        if bn is None or cfg["dry_run"]:
            log(f"{sym}: [CHẠY THỬ] SẼ MUA {usdt} USDT, cắt lỗ {sl}, chốt lời {tp} (R:R {s1.get('rr_tp1')})")
            record_trade({"time": datetime.now().isoformat(timespec="seconds"), "mode": "dry_run", "symbol": sym,
                          "action": "BUY(sim)", "usdt": usdt, "stop_loss": sl, "take_profit": tp,
                          "price": s1.get("entry")})
            continue

        if bn.open_orders(sym):
            log(f"{sym}: đã có lệnh đang mở cho mã này → không mua thêm")
            continue

        # Kiểm tra giá trên sàn đang nằm giữa cắt lỗ và chốt lời
        f = bn.filters(sym)
        px = bn.price(sym)
        if not (sl < px < tp):
            log(f"{sym}: giá sàn {px} không nằm giữa cắt lỗ {sl} và chốt lời {tp} → bỏ qua")
            continue
        if usdt < f["min_notional"]:
            log(f"{sym}: {usdt} USDT nhỏ hơn mức tối thiểu của sàn ({f['min_notional']}) → bỏ qua")
            continue
        bal = bn.balances()
        if bal.get("USDT", 0.0) < usdt:
            log(f"{sym}: số dư USDT ({bal.get('USDT', 0.0):.2f}) không đủ → bỏ qua")
            continue

        # 1) Mua
        order = bn.market_buy(sym, usdt)
        qty = float(order.get("executedQty", 0))
        fee_base = sum(float(x["commission"]) for x in order.get("fills", []) if x.get("commissionAsset") == f["base"])
        spent = float(order.get("cummulativeQuoteQty", 0))
        avg = spent / qty if qty else px
        free_base = bn.balances().get(f["base"], 0.0)
        sell_qty = round_step(min(qty - fee_base, free_base), f["step"])
        log(f"{sym}: ĐÃ MUA {qty} @ ~{avg:.4f} (tốn {spent:.2f} USDT)")
        record_trade({"time": datetime.now().isoformat(timespec="seconds"), "mode": "testnet" if cfg["testnet"] else "live",
                      "symbol": sym, "action": "BUY", "qty": qty, "price": round(avg, 6), "usdt": round(spent, 2),
                      "stop_loss": sl, "take_profit": tp})
        state["trades_today"] += 1
        open_positions += 1

        # 2) Đặt cắt lỗ + chốt lời ngay
        tick = f["tick"]
        tp_s = fmt(round_step(tp, tick))
        stop_s = fmt(round_step(sl, tick))
        stop_limit_s = fmt(round_step(sl * 0.995, tick))
        try:
            bn.oco_sell(sym, fmt(sell_qty), tp_s, stop_s, stop_limit_s)
            log(f"{sym}: đã đặt lệnh bảo vệ — chốt lời {tp_s}, cắt lỗ {stop_s}")
        except Exception as exc:
            log(f"{sym}: KHÔNG đặt được lệnh bảo vệ ({exc}) → bán lại ngay để an toàn")
            try:
                bn.market_sell(sym, fmt(sell_qty))
                log(f"{sym}: đã bán lại {fmt(sell_qty)}")
                open_positions -= 1
            except Exception as exc2:
                log(f"{sym}: !!! BÁN LẠI CŨNG LỖI ({exc2}). HÃY VÀO SÀN KIỂM TRA THỦ CÔNG NGAY !!!")

    save_state(state)
    log("===== Kết thúc lượt quét =====")


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Bot Spot dựa trên Market Intel")
    ap.add_argument("--once", action="store_true", help="Chạy 1 lượt rồi dừng")
    a = ap.parse_args()

    cfg = load_config()
    bn: Binance | None = None
    key, secret = load_keys()
    if key.strip() and secret.strip():
        bn = Binance(key, secret, cfg["testnet"])
        try:
            bn.sync_time()
            usdt = bn.balances().get("USDT", 0.0)
            log(f"Kết nối Binance {'Testnet' if cfg['testnet'] else 'THẬT'} thành công. Số dư USDT: {usdt:.2f}")
        except Exception as exc:
            log(f"Không kết nối được Binance: {exc}")
            return 1
    elif not cfg["dry_run"]:
        log("Chưa điền API key nên không thể đặt lệnh. Hãy dán key vào file binance_key.txt, hoặc để dry_run = True.")
        return 1
    else:
        log("Chưa điền API key → chỉ chạy thử (in ra lệnh sẽ đặt).")

    while True:
        try:
            run_once(cfg, bn)
        except Exception as exc:
            log(f"Lỗi trong lượt quét: {exc}")
        if a.once:
            return 0
        mins = max(5, int(cfg["interval_minutes"]))
        log(f"Nghỉ {mins} phút... (bấm Ctrl+C để dừng bot)")
        try:
            time.sleep(mins * 60)
        except KeyboardInterrupt:
            log("Đã dừng bot.")
            return 0


if __name__ == "__main__":
    try:
        code = main()
    except KeyboardInterrupt:
        print("Đã dừng bot.")
        code = 0
    except SystemExit as e:
        print(e)
        code = 1
    except Exception as e:
        print(f"Lỗi: {e}")
        code = 1
    input("\nNhấn Enter để đóng cửa sổ...")
    raise SystemExit(code)
