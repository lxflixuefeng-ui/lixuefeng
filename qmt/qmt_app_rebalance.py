# coding: gbk
"""QMT app internal rebalance model.
This script is designed to be mounted inside QMT's internal Python model
runtime and follows the structure of the official live-trading sample:
- keep fast-changing runtime state in a global object
- use init(ContextInfo) + handlebar(ContextInfo)
- bind account in init
- query account/position/order/deal through get_trade_detail_data
Live rebalance with persisted plan snapshots:
- always produce a rebalance plan and write it to local files
- submit live passorder instructions when a real rebalance is needed
- avoid duplicate successful submissions on the same day unless forced
- log why the plan would or would not execute
Recommended deployment:
- QMT model period: 1 minute
- bind the real stock account in the model UI
- mount this script from QMT's python directory
"""
import datetime
import json
import os
import time
import traceback
from math import floor
PROJECT_ROOT = r"D:\BSE"
PROFILE_PATH = r"D:\BSE\config\profiles\default.json"
STATE_PATH = r"D:\BSE\logs\qmt_app_rebalance_state.json"
SNAPSHOT_PATH = r"D:\BSE\logs\qmt_app_rebalance_snapshot.json"
LEGACY_SNAPSHOT_PATH = r"D:\BSE\logs\qmt_app_rebalance_dry_run_snapshot.json"
LOG_PATH = r"D:\BSE\logs\qmt_app_rebalance.log"
NET_VALUE_PATH = r"D:\BSE\logs\qmt_net_value.json"
LEGACY_LOG_PATH = r"D:\BSE\logs\qmt_app_rebalance_dry_run.log"
BOOTSTRAP_LOG_PATH = r"D:\BSE\logs\qmt_app_rebalance_bootstrap.log"
DEFAULT_SIGNAL_PATH = r"D:\BSE\signal_data\top20\bse_v2_latest.json"
DEFAULT_SIGNAL_STAGE_PATH = r"D:\BSE\logs\top20\signal_stage_latest.json"
DAILY_ASSET_DIR = r"D:\BSE\signal_data\top20"
FORCED_ACCOUNT_ID = "5612021529"
FORCED_ACCOUNT_TYPE = "STOCK"
BENCHMARK_SYMBOL = "899050.BJ"
SIGNAL_REQUIRED_PREFIX = "9"
EXPECTED_SIGNAL_SOURCE_TABLE = "alpha_th_cs_MFAGRU"
TRADE_ALLOWED_SYMBOLS = []
FIXED_CAPITAL_LIMIT = 100000.0
ENABLE_LIVE_TRADING = True
LIVE_PRICE_TYPE_HINT = 14
LIVE_QUICK_TRADE = 2
LIVE_STRATEGY_NAME = "BSE_REBALANCE"
# True means only allow execution during the configured open window.
# False means ignore the open-window restriction and allow all-day execution.
ENABLE_OPEN_WINDOW_GUARD = False
OPEN_WINDOW_START = "093000"
OPEN_WINDOW_END = "094000"
ENABLE_VERBOSE_RUNTIME_LOG = False
ENABLE_CONTEXT_PERIOD_GUARD = False
EXPECTED_CONTEXT_PERIODS = ["1m", "1min"]
MIN_RUN_INTERVAL_SECONDS = 60
DEFAULT_MIN_LOT = 100
PREVIEW_LIMIT = 12
SUBMIT_COOLDOWN_SECONDS = 5
# True blocks repeated successful submissions on the same day.
# False allows repeated submissions on the same day and only keeps the cooldown guard.
BLOCK_REPEAT_SUBMIT_SAME_DAY = False
# Testing switches for non-open debugging.
FORCE_TRIGGER = False
IGNORE_RECENT_DEAL_GUARD = False
# ====================================
class _State(object):
    def __init__(self):
        self.last_run_ts = 0.0
        self.acct = ""
        self.acct_type = ""
        self.symbols = []
        self.last_snapshot = None
        self.trace_seq = 0
        self.current_trace_id = ""
A = _State()
def _next_trace_id(prefix):
    A.trace_seq += 1
    return "%s#%s" % (prefix, A.trace_seq)
def _preview_values(values, limit=5):
    try:
        seq = list(values or [])
    except Exception:
        return []
    return seq[:limit]
def _project_abspath(raw_value, fallback):
    text = str(raw_value or "").strip()
    if not text:
        return fallback
    if os.path.isabs(text):
        return text
    return os.path.normpath(os.path.join(PROJECT_ROOT, text))
def _ensure_parent(path):
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent)
def _log(message):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = "[qmt_app_rebalance][%s] %s" % (stamp, message)
    print(line)
    for path in [LOG_PATH, LEGACY_LOG_PATH]:
        try:
            _ensure_parent(path)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass
def _bootstrap_log(message, important=False):
    if not ENABLE_VERBOSE_RUNTIME_LOG and not important:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = "[qmt_app_rebalance.bootstrap][%s] %s" % (stamp, message)
    try:
        print(line)
    except Exception:
        pass
    for path in [BOOTSTRAP_LOG_PATH, LOG_PATH, LEGACY_LOG_PATH]:
        try:
            _ensure_parent(path)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass
def _read_json(path, default=None):
    if default is None:
        default = {}
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except Exception as exc:
        _bootstrap_log("read_json failed path=%s error=%s" % (path, exc), important=True)
        raise
def _write_json(path, data):
    _ensure_parent(path)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
    except Exception as exc:
        _bootstrap_log("write_json failed path=%s error=%s" % (path, exc), important=True)
        raise
def _write_snapshot(data):
    for path in [SNAPSHOT_PATH, LEGACY_SNAPSHOT_PATH]:
        _write_json(path, data)
    _bootstrap_log(
        "write_snapshot ok status=%s paths=%s,%s"
        % (
            data.get("status"),
            SNAPSHOT_PATH,
            LEGACY_SNAPSHOT_PATH,
        )
    )
def _safe_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except Exception:
        return default
def _safe_int(value, default=0):
    try:
        if value is None:
            return default
        return int(value)
    except Exception:
        return default
def _symbol_code(symbol):
    text = str(symbol or "").strip()
    if "." in text:
        return text.split(".", 1)[0]
    return text
def _is_signal_candidate(symbol):
    code = _symbol_code(symbol)
    if not code:
        return False
    if SIGNAL_REQUIRED_PREFIX and not code.startswith(SIGNAL_REQUIRED_PREFIX):
        return False
    return True
def _is_trade_allowed(symbol):
    symbol = str(symbol or "").strip()
    if not _is_signal_candidate(symbol):
        return False
    if TRADE_ALLOWED_SYMBOLS and symbol not in TRADE_ALLOWED_SYMBOLS:
        return False
    return True
def _first_attr(obj, names, default=None):
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    return default
def _parse_datetime(value):
    text = str(value or "").strip()
    if not text:
        return None
    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S %z",
        "%Y%m%d %H:%M:%S",
        "%Y%m%d%H%M%S",
        "%Y-%m-%dT%H:%M:%S",
    ]
    for fmt in formats:
        try:
            return datetime.datetime.strptime(text, fmt)
        except Exception:
            continue
    digits = "".join([ch for ch in text if ch.isdigit()])
    if len(digits) >= 14:
        try:
            return datetime.datetime.strptime(digits[:14], "%Y%m%d%H%M%S")
        except Exception:
            return None
    return None
def _parse_order_time(time_value):
    """专门解析QMT订单时间的函数，兼容纯时分秒和完整年月日"""
    text = str(time_value or "").strip()
    if not text:
        return None
    digits = "".join([ch for ch in text if ch.isdigit()])
    now_obj = datetime.datetime.now()
    
    # 如果只有时分秒 (6位，如 093015)
    if len(digits) == 6:
        try:
            dt = datetime.datetime.strptime(digits, "%H%M%S")
            return dt.replace(year=now_obj.year, month=now_obj.month, day=now_obj.day)
        except Exception:
            return None
    # 否则走你原有的多格式解析
    return _parse_datetime(text)
def _same_calendar_day(lhs, rhs):
    if lhs is None or rhs is None:
        return False
    try:
        return lhs.date() == rhs.date()
    except Exception:
        return False
def _context_period(ContextInfo):
    try:
        return str(getattr(ContextInfo, "period", "") or "").strip()
    except Exception:
        return ""
def _normalize_period_text(value):
    return str(value or "").strip().lower().replace("minute", "min")
def _is_expected_context_period(period_text):
    normalized = _normalize_period_text(period_text)
    expected = [_normalize_period_text(item) for item in EXPECTED_CONTEXT_PERIODS]
    return normalized in expected
def _context_debug(ContextInfo):
    data = {
        "context_type": type(ContextInfo).__name__,
        "acct_cache": A.acct,
        "acct_type_cache": A.acct_type,
        "universe_count_cache": len(A.symbols),
    }
    for name in [
        "stockcode",
        "market",
        "period",
        "barpos",
        "timetag",
        "account",
        "accountType",
    ]:
        try:
            if hasattr(ContextInfo, name):
                data[name] = getattr(ContextInfo, name)
        except Exception as exc:
            data[name] = "attr_error:%s" % exc
    return data
def _format_now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
def _symbol_from_position(pos):
    instrument = _first_attr(
        pos,
        ["m_strInstrumentID", "m_strStockCode", "m_strCode", "stock_code"],
        "",
    )
    exchange = _first_attr(
        pos,
        ["m_strExchangeID", "m_strExchange", "exchange_id", "exchange"],
        "",
    )
    instrument = str(instrument or "").strip()
    exchange = str(exchange or "").strip()
    if instrument and exchange:
        return "%s.%s" % (instrument, exchange)
    return instrument
def _symbol_from_row(row):
    return _symbol_from_position(row)
def _account_summary(account_obj):
    if account_obj is None:
        return {}
    return {
        "available_cash": _safe_float(
            _first_attr(account_obj, ["m_dAvailable", "available", "m_dAvailableBalance"])
        ),
        "total_asset": _safe_float(
            _first_attr(account_obj, ["m_dBalance", "m_dTotalAsset", "balance"])
        ),
        "market_value": _safe_float(
            _first_attr(account_obj, ["m_dMarketValue", "market_value"])
        ),
        "frozen_cash": _safe_float(
            _first_attr(account_obj, ["m_dFrozenBalance", "frozen_cash"])
        ),
    }
def _position_map(positions):
    result = {}
    for pos in positions:
        symbol = _symbol_from_position(pos)
        if not symbol or not _is_signal_candidate(symbol):
            continue
        result[symbol] = {
            "symbol": symbol,
            "volume": _safe_int(_first_attr(pos, ["m_nVolume", "m_dVolume", "volume"])),
            "can_use_volume": _safe_int(
                _first_attr(pos, ["m_nCanUseVolume", "can_use_volume"])
            ),
            "open_price": _safe_float(
                _first_attr(pos, ["m_dOpenPrice", "open_price"]), None
            ),
            "market_value": _safe_float(
                _first_attr(pos, ["m_dMarketValue", "market_value"]), None
            ),
        }
    return result
def _extract_quote(raw, symbol, close_price):
    raw = raw or {}
    bid_prices = raw.get("bidPrice") or []
    ask_prices = raw.get("askPrice") or []
    bid_vols = raw.get("bidVol") or []
    ask_vols = raw.get("askVol") or []
    last_price = _safe_float(raw.get("lastPrice"))
    bid1 = _safe_float(bid_prices[0] if bid_prices else 0.0)
    ask1 = _safe_float(ask_prices[0] if ask_prices else 0.0)
    bid_vol1 = _safe_int(bid_vols[0] if bid_vols else 0)
    ask_vol1 = _safe_int(ask_vols[0] if ask_vols else 0)
    buy_price = ask1 or last_price or _safe_float(close_price)
    sell_price = bid1 or last_price or _safe_float(close_price)
    mark_price = last_price or ask1 or bid1 or _safe_float(close_price)
    return {
        "symbol": symbol,
        "last_price": last_price,
        "bid1": bid1,
        "ask1": ask1,
        "bid_vol1": bid_vol1,
        "ask_vol1": ask_vol1,
        "buy_price": buy_price,
        "sell_price": sell_price,
        "mark_price": mark_price,
        "raw_available": bool(raw),
    }
def _fallback_price_from_position(position_row):
    position_row = position_row or {}
    volume = _safe_int(position_row.get("volume"))
    market_value = _safe_float(position_row.get("market_value"))
    if volume > 0 and market_value > 0:
        return market_value / float(volume)
    return _safe_float(position_row.get("open_price"))
def _load_signal():
    profile = _load_profile()
    signal_path = profile.get("signal_path") or DEFAULT_SIGNAL_PATH
    signal_stage_path = profile.get("signal_stage_path") or DEFAULT_SIGNAL_STAGE_PATH
    _bootstrap_log(
        "load_signal path=%s exists=%s stage_path=%s stage_exists=%s"
        % (
            signal_path,
            os.path.exists(signal_path),
            signal_stage_path,
            os.path.exists(signal_stage_path),
        )
    )
    signal_data = _read_json(signal_path, default={})
    signal_stage = _read_json(signal_stage_path, default={})
    raw_holdings = signal_data.get("holdings") or {}
    holdings = {}
    skipped_count = 0
    for symbol, item in raw_holdings.items():
        if not _is_signal_candidate(symbol):
            skipped_count += 1
            continue
        clean_item = dict(item or {})
        holdings[symbol] = clean_item
    source_table = (
        signal_data.get("source_table")
        or signal_stage.get("source_table")
        or ""
    )
    if source_table:
        signal_data["source_table"] = source_table
    if signal_stage.get("status") is not None:
        signal_data["signal_stage_status"] = signal_stage.get("status")
    if signal_stage.get("updated_at_bjt") is not None:
        signal_data["signal_stage_updated_at_bjt"] = signal_stage.get("updated_at_bjt")
    signal_data["source_path"] = signal_path
    signal_data["signal_stage_path"] = signal_stage_path
    _bootstrap_log(
        "load_signal done date=%s position_time=%s raw_holdings=%s filtered_holdings=%s skipped=%s source_table=%s stage_status=%s preview=%s"
        % (
            signal_data.get("date"),
            signal_data.get("position_time"),
            len(raw_holdings),
            len(holdings),
            skipped_count,
            source_table,
            signal_data.get("signal_stage_status"),
            _preview_values(sorted(holdings.keys()), 8),
        )
    )
    return signal_data, holdings
def _load_profile():
    _bootstrap_log("load_profile path=%s exists=%s" % (PROFILE_PATH, os.path.exists(PROFILE_PATH)))
    profile = _read_json(PROFILE_PATH, default={})
    log_dir = _project_abspath(profile.get("log_dir"), r"D:\BSE\logs\top20")
    result = {
        "profile_name": profile.get("profile_name") or "default",
        "capital_limit": _safe_float(profile.get("capital_limit"), 100000.0),
        "min_lot": max(_safe_int(profile.get("min_lot"), DEFAULT_MIN_LOT), 1),
        "price_basis": profile.get("price_basis") or "close_then_live_check",
        "execution_price_policy": profile.get("execution_price_policy") or "counterparty_1",
        "signal_path": _project_abspath(profile.get("signal_path"), DEFAULT_SIGNAL_PATH),
        "signal_history_path": _project_abspath(
            profile.get("signal_history_path"),
            r"D:\BSE\signal_data\top20\bse_v2_positions.csv",
        ),
        "signal_state_path": _project_abspath(
            profile.get("signal_state_path"),
            r"D:\BSE\signal_data\top20\bse_v2_run_state.json",
        ),
        "log_dir": log_dir,
        "signal_stage_path": os.path.join(log_dir, "signal_stage_latest.json"),
        "signal_source_table": profile.get("signal_source_table") or EXPECTED_SIGNAL_SOURCE_TABLE,
    }
    _bootstrap_log(
        "load_profile done name=%s capital_limit=%.2f min_lot=%s price_basis=%s exec_policy=%s signal_path=%s log_dir=%s signal_source_table=%s"
        % (
            result.get("profile_name"),
            _safe_float(result.get("capital_limit")),
            _safe_int(result.get("min_lot")),
            result.get("price_basis"),
            result.get("execution_price_policy"),
            result.get("signal_path"),
            result.get("log_dir"),
            result.get("signal_source_table"),
        )
    )
    return result
def _load_state():
    _bootstrap_log("load_state path=%s exists=%s" % (STATE_PATH, os.path.exists(STATE_PATH)))
    state = _read_json(STATE_PATH, default={})
    if not isinstance(state, dict):
        state = {}
    _bootstrap_log(
        "load_state done last_status=%s last_run_at=%s last_submit_at=%s keys=%s"
        % (
            state.get("last_status"),
            state.get("last_run_at"),
            state.get("last_submit_at"),
            _preview_values(sorted(state.keys()), 10),
        )
    )
    return state
def _save_state(state):
    _write_json(STATE_PATH, state)
    _bootstrap_log(
        "save_state ok last_status=%s last_run_at=%s last_submit_at=%s"
        % (
            state.get("last_status"),
            state.get("last_run_at"),
            state.get("last_submit_at"),
        )
    )
def _resolve_account(ContextInfo):
    acct = globals().get("account")
    acct_source = "globals.account"
    if not acct:
        acct = getattr(ContextInfo, "account", None)
        acct_source = "ContextInfo.account"
    if not acct:
        acct = A.acct
        acct_source = "A.acct"
    if not acct:
        acct = FORCED_ACCOUNT_ID
        acct_source = "FORCED_ACCOUNT_ID"
    acct_type = globals().get("accountType")
    acct_type_source = "globals.accountType"
    if not acct_type:
        acct_type = getattr(ContextInfo, "accountType", None)
        acct_type_source = "ContextInfo.accountType"
    if not acct_type:
        acct_type = A.acct_type
        acct_type_source = "A.acct_type"
    if not acct_type:
        acct_type = FORCED_ACCOUNT_TYPE
        acct_type_source = "FORCED_ACCOUNT_TYPE"
    acct = str(acct or "")
    acct_type = str(acct_type or "")
    _bootstrap_log(
        "resolve_account acct=%s acct_source=%s acct_type=%s acct_type_source=%s"
        % (acct, acct_source, acct_type, acct_type_source)
    )
    return acct, acct_type
def _try_set_account(ContextInfo, acct, acct_type):
    _bootstrap_log("set_account begin acct=%s acct_type=%s" % (acct, acct_type))
    try:
        ContextInfo.set_account(acct, acct_type)
        _log("ContextInfo.set_account ok: %s %s" % (acct, acct_type))
        _bootstrap_log("set_account success via account,type")
        return
    except Exception as exc:
        _log("ContextInfo.set_account(account,type) failed: %s" % exc)
        _bootstrap_log("set_account failed via account,type error=%s" % exc, important=True)
    try:
        ContextInfo.set_account(acct)
        _log("ContextInfo.set_account ok: %s" % acct)
        _bootstrap_log("set_account success via account")
    except Exception as exc:
        _log("ContextInfo.set_account(account) failed: %s" % exc)
        _bootstrap_log("set_account failed via account error=%s" % exc, important=True)
def _merge_universe(ContextInfo, symbols):
    universe = []
    seen = set()
    for symbol in symbols:
        symbol = str(symbol or "").strip()
        if symbol and symbol not in seen:
            universe.append(symbol)
            seen.add(symbol)
    if not universe:
        universe = [BENCHMARK_SYMBOL]
    _bootstrap_log(
        "merge_universe request_count=%s preview=%s"
        % (len(universe), _preview_values(universe, 8))
    )
    try:
        ContextInfo.set_universe(universe)
        A.symbols = universe
        _log("set_universe count=%s" % len(universe))
        _bootstrap_log("merge_universe success count=%s" % len(universe))
    except Exception as exc:
        _log("set_universe failed: %s" % exc)
        _bootstrap_log("merge_universe failed error=%s" % exc, important=True)
def _query_trade_detail_data(acct, acct_type, data_type):
    _bootstrap_log(
        "trade_detail request data_type=%s acct=%s acct_type=%s"
        % (data_type, acct, acct_type)
    )
    try:
        rows = get_trade_detail_data(acct, acct_type, data_type)
    except Exception as exc:
        _bootstrap_log("trade_detail failed data_type=%s error=%s" % (data_type, exc), important=True)
        raise
    row_count = len(rows) if rows else 0
    _bootstrap_log("trade_detail done data_type=%s rows=%s" % (data_type, row_count))
    return rows or []
def _query_full_tick(ContextInfo, symbols):
    _bootstrap_log(
        "full_tick request symbols=%s preview=%s"
        % (len(symbols), _preview_values(symbols, 8))
    )
    try:
        data = ContextInfo.get_full_tick(symbols)
    except Exception as exc:
        _bootstrap_log("full_tick failed error=%s" % exc, important=True)
        raise
    if not isinstance(data, dict):
        _bootstrap_log("full_tick non_dict type=%s" % type(data).__name__, important=True)
        return {}
    _bootstrap_log(
        "full_tick done keys=%s populated=%s"
        % (
            len(data),
            len([symbol for symbol, raw in data.items() if raw]),
        )
    )
    return data
def _within_open_window(now_obj):
    hhmmss = now_obj.strftime("%H%M%S")
    return OPEN_WINDOW_START <= hhmmss < OPEN_WINDOW_END
def _pick_latest_deal_time_from_rows(deal_rows):
    latest = None
    candidate_count = 0
    for row in deal_rows:
        symbol = _symbol_from_row(row)
        if not symbol or not _is_signal_candidate(symbol):
            continue
        candidate_count += 1
        dt_value = _first_attr(
            row,
            [
                "m_strTradeDateTime",
                "m_strDateTime",
                "m_strBusinessTime",
                "m_strTradeTime",
            ],
            "",
        )
        parsed = _parse_datetime(dt_value)
        if parsed is None:
            date_part = _first_attr(
                row,
                ["m_strTradeDate", "m_strDate", "m_nTradeDate", "m_nDate"],
                "",
            )
            time_part = _first_attr(
                row,
                ["m_strTradeTime", "m_nTradeTime", "m_strTime", "m_nTime"],
                "",
            )
            date_text = str(date_part or "").strip()
            time_text = str(time_part or "").strip()
            if date_text and time_text:
                time_digits = "".join([ch for ch in time_text if ch.isdigit()])
                if len(time_digits) >= 6:
                    time_text = "%s:%s:%s" % (
                        time_digits[0:2],
                        time_digits[2:4],
                        time_digits[4:6],
                    )
                parsed = _parse_datetime("%s %s" % (date_text, time_text))
        if parsed and (latest is None or parsed > latest):
            latest = parsed
    _bootstrap_log(
        "latest_deal_scan rows=%s candidate_rows=%s latest=%s"
        % (
            len(deal_rows or []),
            candidate_count,
            latest.strftime("%Y-%m-%d %H:%M:%S") if latest else None,
        )
    )
    return latest
def _build_base_targets(holdings, capital_limit, min_lot):
    targets = {}
    total_weight = 0.0
    for symbol, item in holdings.items():
        weight = _safe_float((item or {}).get("weight"))
        close_price = _safe_float((item or {}).get("close_price"))
        target_cash = capital_limit * weight
        total_weight += weight
        if close_price > 0:
            target_volume = int(floor(target_cash / close_price / float(min_lot)) * min_lot)
        else:
            target_volume = 0
        targets[symbol] = {
            "symbol": symbol,
            "weight": weight,
            "close_price": close_price,
            "base_target_cash": round(target_cash, 4),
            "base_target_volume": max(target_volume, 0),
        }
    _bootstrap_log(
        "build_base_targets count=%s total_weight=%.6f capital_limit=%.2f min_lot=%s preview=%s"
        % (
            len(targets),
            total_weight,
            capital_limit,
            min_lot,
            _preview_values(sorted(targets.keys()), 8),
        )
    )
    return targets
def _apply_live_rescale(base_targets, quote_map, capital_limit, min_lot):
    total_estimated_cost = 0.0
    live_targets = {}
    for symbol, base in base_targets.items():
        quote = quote_map.get(symbol) or {}
        live_price = _safe_float(quote.get("buy_price")) or _safe_float(base.get("close_price"))
        desired_cash = _safe_float(base.get("base_target_cash"))
        if live_price > 0:
            desired_volume = int(floor(desired_cash / live_price / float(min_lot)) * min_lot)
        else:
            desired_volume = 0
        estimated_cost = desired_volume * live_price
        total_estimated_cost += estimated_cost
        live_targets[symbol] = {
            "symbol": symbol,
            "weight": _safe_float(base.get("weight")),
            "close_price": _safe_float(base.get("close_price")),
            "live_price": live_price,
            "base_target_cash": _safe_float(base.get("base_target_cash")),
            "base_target_volume": _safe_int(base.get("base_target_volume")),
            "target_cash": desired_cash,
            "target_volume": desired_volume,
            "estimated_cost": round(estimated_cost, 4),
            "rescaled": False,
            "rescale_ratio": 1.0,
        }
    if total_estimated_cost <= 0 or total_estimated_cost <= capital_limit:
        _bootstrap_log(
            "apply_live_rescale no_rescale total_estimated_cost=%.4f capital_limit=%.2f target_count=%s"
            % (total_estimated_cost, capital_limit, len(live_targets))
        )
        return live_targets, 1.0, round(total_estimated_cost, 4)
    ratio = capital_limit / total_estimated_cost
    rescaled_total = 0.0
    for symbol, item in live_targets.items():
        scaled_cash = _safe_float(item.get("base_target_cash")) * ratio
        live_price = _safe_float(item.get("live_price"))
        if live_price > 0:
            scaled_volume = int(floor(scaled_cash / live_price / float(min_lot)) * min_lot)
        else:
            scaled_volume = 0
        scaled_cost = scaled_volume * live_price
        item["target_cash"] = round(scaled_cash, 4)
        item["target_volume"] = scaled_volume
        item["estimated_cost"] = round(scaled_cost, 4)
        item["rescaled"] = True
        item["rescale_ratio"] = round(ratio, 8)
        rescaled_total += scaled_cost
    _bootstrap_log(
        "apply_live_rescale rescaled ratio=%.8f total_before=%.4f total_after=%.4f"
        % (ratio, total_estimated_cost, rescaled_total)
    )
    return live_targets, ratio, round(rescaled_total, 4)
def _plan_sells(symbol, current_pos, target_volume, quote, min_lot):
    current_volume = _safe_int(current_pos.get("volume"))
    can_use = _safe_int(current_pos.get("can_use_volume"), current_volume)
    target_volume = _safe_int(target_volume)
    delta = target_volume - current_volume
    if delta >= 0 or can_use <= 0:
        return None
    desired_sell = min(abs(delta), can_use)
    if desired_sell < min_lot:
        if current_volume <= min_lot and target_volume == 0:
            plan_volume = desired_sell
        else:
            return None
    else:
        plan_volume = int(floor(desired_sell / float(min_lot)) * min_lot)
    remaining = current_volume - plan_volume
    if target_volume == 0 and 0 < remaining < min_lot and can_use >= current_volume:
        plan_volume = current_volume
    if plan_volume <= 0:
        return None
    price = _safe_float(quote.get("sell_price"))
    if price <= 0:
        _bootstrap_log(
            "plan sell warning symbol=%s non_positive_price=%s current=%s target=%s"
            % (symbol, price, current_volume, target_volume),
            important=True,
        )
    return {
        "symbol": symbol,
        "side": "sell",
        "price_policy": "counterparty_1",
        "planned_price": price,
        "price_type_hint": 14,
        "current_volume": current_volume,
        "target_volume": target_volume,
        "delta_volume": delta,
        "order_volume": plan_volume,
        "estimated_amount": round(plan_volume * price, 4),
        "remark": "rebalance sell to target",
    }
def _plan_buys(symbol, current_pos, target_volume, quote, min_lot):
    current_volume = _safe_int(current_pos.get("volume"))
    target_volume = _safe_int(target_volume)
    delta = target_volume - current_volume
    if delta <= 0:
        return None
    plan_volume = int(floor(delta / float(min_lot)) * min_lot)
    if plan_volume < min_lot:
        return None
    price = _safe_float(quote.get("buy_price"))
    if price <= 0:
        _bootstrap_log(
            "plan buy warning symbol=%s non_positive_price=%s current=%s target=%s"
            % (symbol, price, current_volume, target_volume),
            important=True,
        )
    return {
        "symbol": symbol,
        "side": "buy",
        "price_policy": "counterparty_1",
        "planned_price": price,
        "price_type_hint": 14,
        "current_volume": current_volume,
        "target_volume": target_volume,
        "delta_volume": delta,
        "order_volume": plan_volume,
        "estimated_amount": round(plan_volume * price, 4),
        "remark": "rebalance buy to target",
    }
def _top_preview(items, limit):
    ranked = sorted(
        items,
        key=lambda row: abs(_safe_float(row.get("estimated_amount"))),
        reverse=True,
    )
    return ranked[:limit]
def _build_plan_fingerprint(orders):
    parts = []
    for item in orders:
        parts.append(
            "%s|%s|%s"
            % (
                str(item.get("side") or ""),
                str(item.get("symbol") or ""),
                _safe_int(item.get("order_volume")),
            )
        )
    parts.sort()
    return "||".join(parts)
def _submit_live_orders(ContextInfo, acct, acct_type, sell_orders, buy_orders):
    results = []
    buy_code = 23 if acct_type == "STOCK" else 33
    sell_code = 24 if acct_type == "STOCK" else 34
    _bootstrap_log(
        "submit_batch begin acct=%s acct_type=%s sell_orders=%s buy_orders=%s live_enabled=%s"
        % (acct, acct_type, len(sell_orders), len(buy_orders), ENABLE_LIVE_TRADING)
    )
    for order in sell_orders + buy_orders:
        symbol = order.get("symbol")
        price = _safe_float(order.get("planned_price"))
        volume = _safe_int(order.get("order_volume"))
        side = order.get("side")
        op_code = buy_code if side == "buy" else sell_code
        remark = "%s %s %s %s" % (
            LIVE_STRATEGY_NAME,
            side,
            symbol,
            _format_now(),
        )
        result = {
            "symbol": symbol,
            "side": side,
            "order_volume": volume,
            "planned_price": price,
            "op_code": op_code,
            "submitted": False,
            "remark": remark,
        }
        _bootstrap_log(
            "submit_order begin side=%s symbol=%s volume=%s price=%.4f op_code=%s"
            % (side, symbol, volume, price, op_code)
        )
        if not _is_trade_allowed(symbol):
            result["error"] = "symbol_not_in_trade_whitelist"
            _bootstrap_log(
                "submit_order skip side=%s symbol=%s reason=%s"
                % (side, symbol, result["error"])
            )
            results.append(result)
            continue
        if volume <= 0:
            result["error"] = "non_positive_volume"
            _bootstrap_log(
                "submit_order skip side=%s symbol=%s reason=%s"
                % (side, symbol, result["error"])
            )
            results.append(result)
            continue
        if not ENABLE_LIVE_TRADING:
            result["error"] = "live_trading_disabled"
            _bootstrap_log(
                "submit_order skip side=%s symbol=%s reason=%s"
                % (side, symbol, result["error"])
            )
            results.append(result)
            continue
        try:
            passorder(
                op_code,
                1101,
                acct,
                symbol,
                LIVE_PRICE_TYPE_HINT,
                -1,
                volume,
                LIVE_STRATEGY_NAME,
                LIVE_QUICK_TRADE,
                remark,
                ContextInfo,
            )
            result["submitted"] = True
            _bootstrap_log(
                "submit_order success side=%s symbol=%s volume=%s"
                % (side, symbol, volume)
            )
        except Exception as exc:
            result["error"] = str(exc)
            _bootstrap_log(
                "submit_order failed side=%s symbol=%s error=%s"
                % (side, symbol, exc)
            )
        results.append(result)
    _bootstrap_log(
        "submit_batch done total=%s success=%s"
        % (
            len(results),
            len([row for row in results if row.get("submitted")]),
        )
    )
    return results
def _cancel_stuck_orders(ContextInfo, acct, acct_type, timeout_seconds=30):
    order_rows = _query_trade_detail_data(acct, acct_type, "order")
    if not order_rows:
        return 0
        
    now_obj = datetime.datetime.now()
    cancel_count = 0
    
    for row in order_rows:
        # 1. 策略标签校验：只动本策略发出的订单，绝不误伤手动操作或其他策略
        remark = _first_attr(row, ["m_strRemark", "remark", "m_strOrderRemark"], "")
        if LIVE_STRATEGY_NAME not in str(remark):
            continue
            
        # 2. 状态校验：过滤掉已经终结的订单
        # QMT常规终结状态码: 53=部撤, 54=已撤, 56=已成, 57=废单
        status = _safe_int(_first_attr(row, ["m_nOrderStatus", "status", "order_status"]))
        if status in [53, 54, 56, 57]: 
            continue
            
        # 3. 超时校验：检查挂单是否超过了设定的阈值（例如30秒）
        time_str = _first_attr(row, ["m_strOrderTime", "order_time", "m_strTime"], "")
        order_dt = _parse_order_time(time_str)
        
        if order_dt:
            elapsed = (now_obj - order_dt).total_seconds()
            if elapsed < timeout_seconds:
                continue # 还没超时，继续等待
        else:
            # 如果解析不出时间，为了实盘安全，默认在下一轮循环时直接清理
            elapsed = "UNKNOWN"
            
        # 4. 满足撤单条件，执行物理撤单 (严格遵守官方 cancel 文档规范)
        # 优先取 QMT 本地单号 m_strOrderID
        raw_order_id = _first_attr(row, ["m_strOrderID", "m_strOrderSysID", "order_id"])
        
        if raw_order_id:
            # 强制将前三个参数转换为规范要求的 string 类型
            str_order_id = str(raw_order_id).strip()
            str_acct = str(acct).strip()
            str_acct_type = str(acct_type).strip()
            
            try:
                # 调用官方接口，并接收 bool 返回值
                is_sent = cancel(str_order_id, str_acct, str_acct_type, ContextInfo)
                
                if is_sent:
                    _bootstrap_log(
                        "【超时撤单】信号发送成功 -> 订单号: %s, 账户: %s, 已挂单时间: %s 秒" 
                        % (str_order_id, str_acct, elapsed), 
                        important=True
                    )
                    cancel_count += 1
                else:
                    _bootstrap_log(
                        "【超时撤单】信号发送失败 (底层返回False) -> 订单号: %s" 
                        % str_order_id, 
                        important=True
                    )
            except Exception as exc:
                _bootstrap_log("【超时撤单】调用异常 -> 订单号: %s, 原因: %s" % (str_order_id, exc), important=True) 
                
    return cancel_count
	# ==================== 新增：监控与报警模块 ====================
def _print_monitor_dashboard(account_summary, positions, order_rows):
    """控制台与日志展示：资产、持仓与活跃委托"""
    _log("\n" + "="*15 + " 资金与持仓监控 " + "="*15)
    _log("总资产: %.2f | 可用资金: %.2f | 总市值: %.2f | 冻结: %.2f" % (
        _safe_float(account_summary.get('total_asset')),
        _safe_float(account_summary.get('available_cash')),
        _safe_float(account_summary.get('market_value')),
        _safe_float(account_summary.get('frozen_cash'))
    ))
    
    _log("-" * 45)
    active_positions = [pos for sym, pos in positions.items() if _safe_int(pos.get('volume')) > 0]
    _log("当前持仓标的: %s 只" % len(active_positions))
    for pos in active_positions:
        _log("  -> 标的: %s | 总持仓: %s | 可用数量: %s | 开仓价: %.3f" % (
            pos.get('symbol'), 
            pos.get('volume'), 
            pos.get('can_use_volume'), 
            _safe_float(pos.get('open_price'))
        ))

    _log("-" * 45)
    # QMT常规状态码: 53=部撤, 54=已撤, 56=已成, 57=废单。不在这里面的即为未完全成交的活跃单
    active_orders = [
        o for o in order_rows 
        if _safe_int(_first_attr(o, ["m_nOrderStatus", "status", "order_status"])) not in [53, 54, 56, 57]
    ]
    _log("活跃挂单 (未完全成交): %s 笔" % len(active_orders))
    for o in active_orders:
        sym = _symbol_from_row(o)
        price = _safe_float(_first_attr(o, ["m_dPrice", "price", "order_price"]))
        vol = _safe_int(_first_attr(o, ["m_nVolume", "volume", "order_volume"]))
        remark = _first_attr(o, ["m_strRemark", "remark", "m_strOrderRemark"], "")
        _log("  -> 标的: %s | 价格: %.2f | 数量: %s | 备注: %s" % (sym, price, vol, remark))
    _log("="*46 + "\n")


def _record_daily_net_value(account_summary, positions, deal_rows, signal_ratio="85.00%"):
    """盘后结算净值、检查回撤报警，并导出飞书报告所需数据"""
    now_obj = datetime.datetime.now()
    today_str = now_obj.strftime("%Y-%m-%d")
    
    record = _read_json(NET_VALUE_PATH, default={"history": {}, "high_water_mark": 0.0})
    
    # 防重：如果今天已经结算过，直接跳过
    if today_str in record.get("history", {}):
        return

    current_asset = _safe_float(account_summary.get("total_asset", 0))
    if current_asset <= 0:
        return

    # ================= 1. 组装今日持仓 =================
    active_positions = [pos for sym, pos in positions.items() if _safe_int(pos.get('volume')) > 0]
    pos_list = [f"{pos.get('symbol')} {pos.get('volume')}股" for pos in active_positions]
    current_pos_str = ", ".join(pos_list) if pos_list else "空仓"

    # ================= 2. 提取昨日数据并计算收益 =================
    history_dates = sorted(list(record.get("history", {}).keys()))
    yesterday_asset = current_asset
    prev_pos_str = "无历史记录"
    
    if len(history_dates) > 0:
        last_date = history_dates[-1] # 取最后一天
        last_day_data = record["history"][last_date]
        yesterday_asset = _safe_float(last_day_data.get("total_asset", current_asset))
        prev_pos_str = last_day_data.get("positions", "空仓")

    
# ================= 方案一修正：手动计算真实持仓市值 =================
    real_market_value = 0.0
    for sym, pos_info in positions.items():
        vol = _safe_int(pos_info.get("volume"))
        if vol > 0:
            # 优先尝试使用持仓明细里自带的市值
            mv = _safe_float(pos_info.get("market_value"))
            if mv > 0:
                real_market_value += mv
            else:
                # 兜底：如果明细里的市值也是0，就用 数量 * 开仓均价 估算
                open_price = _safe_float(pos_info.get("open_price"))
                real_market_value += (vol * open_price)

    market_value = real_market_value
    available_cash = _safe_float(account_summary.get("available_cash", 0))
    
    # ?? 极其重要的一步：
    # 因为 QMT 底层把北交所市值算成了0，所以它给你的总资产 (current_asset) 极大概率也是错的（只剩现金了）。
    # 因此我们必须用真实的市值，把总资产也重新算一遍！
    current_asset = available_cash + market_value
	# ================= 插入新增：导出极简格式的资产 JSON =================
    try:
        asset_data = {
            "date": today_str,
            "asset": round(current_asset, 2)
        }
        
        # 【修改点】：不再使用 safe_date_str，直接固定文件名为 asset_latest.json
        _ensure_parent(DAILY_ASSET_DIR + "\\")
        asset_file_path = os.path.join(DAILY_ASSET_DIR, "asset_latest.json")
        
        # 使用 "w" 模式打开文件，Python 会自动清空原文件并写入最新内容，实现完美覆盖
        with open(asset_file_path, "w", encoding="utf-8") as f:
            json.dump(asset_data, f, ensure_ascii=False, indent=2)
            
        _log(f"?? 每日极简资产 JSON 已成功更新并覆盖至: {asset_file_path}")
    except Exception as exc:
        _log(f"导出极简资产 JSON 失败: {exc}")
    # =================================================================
	# 计算绝对收益
    abs_return_val = current_asset - yesterday_asset
    abs_return_pct = (abs_return_val / yesterday_asset * 100) if yesterday_asset > 0 else 0.0
    abs_return_str = f"{abs_return_val:+.2f} 元 ({abs_return_pct:+.2f}%)"

    actual_ratio = (market_value / current_asset * 100) if current_asset > 0 else 0.0
    cash_ratio = (available_cash / current_asset * 100) if current_asset > 0 else 0.0
    actual_ratio_str = f"{actual_ratio:.2f}% (预留 {cash_ratio:.2f}% 现金)"
    # ===============================================================
	# ▼▼▼ 新增：遍历今天的 deal_rows 计算总成交金额与换手率 ▼▼▼
    daily_traded_value = 0.0
    if deal_rows:
        for deal in deal_rows:
            # 兼容 QMT 中成交金额的不同字段名
            deal_amount = _safe_float(_first_attr(deal, ["m_dTradeAmount", "trade_amount", "m_dTurnover", "turnover", "m_dAmount"]))
            daily_traded_value += deal_amount

    # 换手率 = 今日双边成交总额 / 今日账户总资产
    turnover_pct = (daily_traded_value / current_asset * 100) if current_asset > 0 else 0.0
    turnover_str = f"{turnover_pct:.2f}%"

    # ================= 3. 导出给外部脚本的数据 =================
    # ?? 请确保 D 盘有这个路径，或者改成你需要的路径
    FEISHU_DATA_PATH = "D:/飞书推送报告/feishu_report.json" 
    feishu_data = {
        "current_pos": current_pos_str,
        "prev_pos": prev_pos_str,
        "turnover_rate": "turnover_str",        # 如果你有计算换手率的逻辑可以填入
        "abs_return": abs_return_str,
        "rel_return": "--",           # 相对收益
        "signal_ratio": signal_ratio,
        "actual_ratio": actual_ratio_str
    }
    _write_json(FEISHU_DATA_PATH, feishu_data)
    _log(f"? 飞书推送数据已成功导出至: {FEISHU_DATA_PATH}")

    # ================= 4. 原有的最高水位与回撤计算 =================
    high_water_mark = _safe_float(record.get("high_water_mark", 0.0))
    if current_asset > high_water_mark:
        high_water_mark = current_asset
        record["high_water_mark"] = high_water_mark

    drawdown = 0.0
    if high_water_mark > 0:
        drawdown = (high_water_mark - current_asset) / high_water_mark

    # 写入历史记录 (注意：这里增加了 "positions" 字段，为了明天能读到昨天的持仓)
    if "history" not in record:
        record["history"] = {}
        
    record["history"][today_str] = {
        "total_asset": current_asset,
        "positions": current_pos_str,  # 新增
        "high_water_mark": high_water_mark,
        "drawdown": drawdown,
        "record_time": now_obj.strftime("%Y-%m-%d %H:%M:%S")
    }
    _write_json(NET_VALUE_PATH, record)

    # 打印日志
    _log("\n" + "*"*10 + "【每日盘后结算报告】" + "*"*10)
    _log("结算日期: %s" % today_str)
    _log("当日总资产: %.2f" % current_asset)
    _log("当前最大回撤: %.2f%%" % (drawdown * 100))
    if drawdown >= 0.05:
        _log("【!!! 风控严重警告 !!!】当前账户回撤达到 %.2f%%，已突破 5%% 警戒阈值！" % (drawdown * 100))
    _log("*"*38 + "\n")
# ==============================================================
def _run_rebalance(ContextInfo):
    trace_id = A.current_trace_id or _next_trace_id("run")
    now_obj = datetime.datetime.now()
    acct, acct_type = _resolve_account(ContextInfo)
	# ==================== 【新织入的自动撤单风控】 ====================
    if acct and acct_type:
        # 在对账前，先把上一轮卡死的单子撤掉。这里设置超时时间为 30 秒
        _cancel_stuck_orders(ContextInfo, acct, acct_type, timeout_seconds=30)
        # 可选：如果刚发起了撤单，可以微休眠 0.2 秒让底层交易所状态同步，也可以不加靠下一轮迭代
        # time.sleep(0.2) 
    # ================================================================
    profile = _load_profile()
    state = _load_state()
	# ==================== 【新增：跨日重置已完成标的列表】 ====================
    now_obj = datetime.datetime.now()
    today_str = now_obj.strftime("%Y-%m-%d")
    if state.get("rebalance_date") != today_str:
        state["rebalance_date"] = today_str
        state["completed_symbols"] = []
    
    # 将已完成的标的存入集合，便于后续 O(1) 查找过滤
    completed_symbols = set(state.get("completed_symbols", []))
    newly_completed = []
    # ========================================================================
    signal_data, holdings = _load_signal()
    signal_symbols = sorted(holdings.keys())
    capital_limit = FIXED_CAPITAL_LIMIT
    min_lot = _safe_int(profile.get("min_lot"), DEFAULT_MIN_LOT)
    force_flag = bool(FORCE_TRIGGER)
    signal_source_table = str(signal_data.get("source_table") or "")
    expected_signal_source_table = str(
        profile.get("signal_source_table") or EXPECTED_SIGNAL_SOURCE_TABLE
    )
    context_period = _context_period(ContextInfo)
    context_period_ok = True
    if context_period:
        context_period_ok = _is_expected_context_period(context_period)
    signal_source_ok = True
    if expected_signal_source_table and signal_source_table:
        signal_source_ok = signal_source_table == expected_signal_source_table
    _bootstrap_log(
        "run enter trace_id=%s now=%s signal_file_exists=%s signal_date=%s holdings=%s profile=%s min_lot=%s force=%s signal_source_table=%s expected_source_table=%s signal_source_ok=%s signal_path=%s context_period=%s expected_periods=%s context_period_ok=%s"
        % (
            trace_id,
            now_obj.strftime("%Y-%m-%d %H:%M:%S"),
            os.path.exists(profile.get("signal_path") or DEFAULT_SIGNAL_PATH),
            signal_data.get("date"),
            len(signal_symbols),
            profile.get("profile_name"),
            min_lot,
            force_flag,
            signal_source_table,
            expected_signal_source_table,
            signal_source_ok,
            profile.get("signal_path"),
            context_period,
            EXPECTED_CONTEXT_PERIODS,
            context_period_ok,
        )
    )
    _bootstrap_log(
        "run state trace_id=%s last_status=%s last_submit_at=%s last_submitted_order_count=%s last_signal_date=%s"
        % (
            trace_id,
            state.get("last_status"),
            state.get("last_submit_at"),
            state.get("last_submitted_order_count"),
            state.get("last_signal_date"),
        )
    )
    _log(
        "run start: trace_id=%s account=%s type=%s signal_date=%s holdings=%s capital_limit=%.2f"
        % (trace_id, acct, acct_type, signal_data.get("date"), len(signal_symbols), capital_limit)
    )
    _bootstrap_log(
        "run signal symbols trace_id=%s count=%s preview=%s"
        % (trace_id, len(signal_symbols), _preview_values(signal_symbols, 10))
    )
    if signal_symbols and signal_symbols != A.symbols:
        _merge_universe(ContextInfo, [BENCHMARK_SYMBOL] + signal_symbols)
    if not acct or not acct_type:
        _log("account unavailable, skip")
        _bootstrap_log(
            "run abort trace_id=%s account unavailable acct=%s acct_type=%s"
            % (trace_id, acct, acct_type),
            important=True,
        )
        snapshot = {
            "status": "blocked_account_missing",
            "generated_at": _format_now(),
            "account_id": acct,
            "account_type": acct_type,
        }
        _write_snapshot(snapshot)
        A.last_snapshot = snapshot
        return
    in_window = _within_open_window(now_obj)
    account_rows = _query_trade_detail_data(acct, acct_type, "account")
    position_rows = _query_trade_detail_data(acct, acct_type, "position")
    order_rows = _query_trade_detail_data(acct, acct_type, "order")
    deal_rows = _query_trade_detail_data(acct, acct_type, "deal")
    _bootstrap_log(
        "run trade detail fetched trace_id=%s account_rows=%s position_rows=%s order_rows=%s deal_rows=%s"
        % (trace_id, len(account_rows), len(position_rows), len(order_rows), len(deal_rows))
    )
    account_obj = account_rows[0] if account_rows else None
    account_summary = _account_summary(account_obj)
    positions = _position_map(position_rows)
	# ------------- 新增：每轮检查时打印资金持仓面板 -------------
    _print_monitor_dashboard(account_summary, positions, order_rows)
	
	# ==================== 【修改：早盘结束后触发结算与飞书数据导出】 ====================
    # 计算真实的信号总权重 (将 holdings 里所有标的的 weight 累加，转为百分比字符串)
    total_signal_weight = sum([_safe_float(item.get("weight", 0)) for item in holdings.values()])
    real_signal_ratio_str = f"{total_signal_weight * 100:.2f}%"
	
	# ==================== 【修改：早盘结束后触发结算与飞书数据导出】 ====================
    # 既然策略 9:35 停止，我们在 9:35:00 的这根 K 线触发数据写入
    # 如果你担心 9:35 准点策略就被强杀，可以改成 "093450" (9点34分50秒) 提前十秒写入
    if now_obj.strftime("%H%M%S") >= "093500":
        _record_daily_net_value(account_summary, positions, deal_rows, signal_ratio=real_signal_ratio_str)
    # ==============================================================================
    # ------------------------------------------------------------
    _bootstrap_log(
        "run account summary trace_id=%s available=%.2f total=%.2f market_value=%.2f frozen=%.2f positions=%s"
        % (
            trace_id,
            _safe_float(account_summary.get("available_cash")),
            _safe_float(account_summary.get("total_asset")),
            _safe_float(account_summary.get("market_value")),
            _safe_float(account_summary.get("frozen_cash")),
            len(positions),
        )
    )
    latest_deal_local = (
        _parse_datetime(state.get("last_seen_deal_at"))
        or _parse_datetime(state.get("last_deal_at"))
    )
    latest_deal_rows = _pick_latest_deal_time_from_rows(deal_rows)
    latest_deal_at = latest_deal_rows or latest_deal_local
    _bootstrap_log(
        "run latest_deal trace_id=%s from_rows=%s from_state=%s selected=%s"
        % (
            trace_id,
            latest_deal_rows.strftime("%Y-%m-%d %H:%M:%S") if latest_deal_rows else None,
            latest_deal_local.strftime("%Y-%m-%d %H:%M:%S") if latest_deal_local else None,
            latest_deal_at.strftime("%Y-%m-%d %H:%M:%S") if latest_deal_at else None,
        )
    )
    if latest_deal_at is not None:
        state["last_seen_deal_at"] = latest_deal_at.strftime("%Y-%m-%d %H:%M:%S")
        state["last_deal_at"] = state["last_seen_deal_at"]
    gate_reasons = []
    open_window_blocked = bool(ENABLE_OPEN_WINDOW_GUARD and not in_window and not force_flag)
    if not account_rows:
        gate_reasons.append("account_query_empty")
    if signal_source_table and not signal_source_ok:
        gate_reasons.append("signal_source_table_mismatch")
    if ENABLE_CONTEXT_PERIOD_GUARD and context_period and not context_period_ok:
        gate_reasons.append("unexpected_context_period_%s" % context_period)
    base_targets = _build_base_targets(holdings, capital_limit, min_lot)
    quote_symbols = sorted(set(signal_symbols + list(positions.keys())))
    quote_raw = _query_full_tick(ContextInfo, quote_symbols)
    quote_map = {}
    for symbol in quote_symbols:
        base = base_targets.get(symbol) or {}
        current_pos = positions.get(symbol) or {}
        fallback_price = _safe_float(base.get("close_price")) or _fallback_price_from_position(
            current_pos
        )
        quote_map[symbol] = _extract_quote(
            quote_raw.get(symbol),
            symbol,
            fallback_price,
        )
    _bootstrap_log(
        "run quote fetched trace_id=%s requested=%s signal_symbols=%s position_symbols=%s with_raw=%s"
        % (
            trace_id,
            len(quote_symbols),
            len(signal_symbols),
            len(positions),
            len([symbol for symbol, raw in quote_raw.items() if raw]),
        )
    )
    live_targets, rescale_ratio, estimated_target_cost = _apply_live_rescale(
        base_targets,
        quote_map,
        capital_limit,
        min_lot,
    )
    buy_orders = []
    sell_orders = []
    all_symbols = sorted(set(list(live_targets.keys()) + list(positions.keys())))
    for symbol in all_symbols:
		# ==================== 【新增：跳过已完成调仓的标的】 ====================
        if symbol in completed_symbols:
            continue
        # ========================================================================
        try:
            target_row = live_targets.get(symbol) or {
                "target_volume": 0,
                "base_target_volume": 0,
                "close_price": 0.0,
                "live_price": 0.0,
                "estimated_cost": 0.0,
                "weight": 0.0,
            }
            current_pos = positions.get(symbol) or {
                "symbol": symbol,
                "volume": 0,
                "can_use_volume": 0,
                "market_value": 0.0,
            }
			# ==================== 【新增：达标判定并记录】 ====================
            current_vol = _safe_int(current_pos.get("volume"))
            target_vol = _safe_int(target_row.get("target_volume"))
            delta = target_vol - current_vol
            # 判断是否为碎股清仓（目标为0，且当前持仓小于一手）
            is_liquidation = (target_vol == 0 and 0 < current_vol <= min_lot)
            
            # 如果完全达标，或差额不足一手（且非碎股清仓），则视为该标的调仓完成
            if delta == 0 or (abs(delta) < min_lot and not is_liquidation):
                newly_completed.append(symbol)
                _log("【标的达标】 %s 已完成调仓，当前持仓: %s, 目标持仓: %s。今日后续不再处理该标的。" % (symbol, current_vol, target_vol))
                continue
            # ==================================================================
            quote = quote_map.get(symbol) or _extract_quote({}, symbol, target_row.get("close_price"))
            sell_plan = _plan_sells(symbol, current_pos, target_row.get("target_volume"), quote, min_lot)
            if sell_plan:
                sell_orders.append(sell_plan)
                _bootstrap_log(
                    "plan sell trace_id=%s symbol=%s current=%s target=%s volume=%s price=%.4f"
                    % (
                        trace_id,
                        symbol,
                        _safe_int(current_pos.get("volume")),
                        _safe_int(target_row.get("target_volume")),
                        _safe_int(sell_plan.get("order_volume")),
                        _safe_float(sell_plan.get("planned_price")),
                    )
                )
            buy_plan = _plan_buys(symbol, current_pos, target_row.get("target_volume"), quote, min_lot)
            if buy_plan:
                buy_orders.append(buy_plan)
                _bootstrap_log(
                    "plan buy trace_id=%s symbol=%s current=%s target=%s volume=%s price=%.4f"
                    % (
                        trace_id,
                        symbol,
                        _safe_int(current_pos.get("volume")),
                        _safe_int(target_row.get("target_volume")),
                        _safe_int(buy_plan.get("order_volume")),
                        _safe_float(buy_plan.get("planned_price")),
                    )
                )
        except Exception:
            _bootstrap_log(
                "plan symbol failed trace_id=%s symbol=%s detail=\n%s"
                % (trace_id, symbol, traceback.format_exc()),
                important=True,
            )
            raise
    estimated_sell_amount = round(
        sum([_safe_float(item.get("estimated_amount")) for item in sell_orders]),
        4,
    )
    estimated_buy_amount = round(
        sum([_safe_float(item.get("estimated_amount")) for item in buy_orders]),
        4,
    )
    available_cash = _safe_float(account_summary.get("available_cash"))
    net_cash_need = round(max(estimated_buy_amount - estimated_sell_amount, 0.0), 4)
    cash_warning = ""
    if available_cash > 0 and net_cash_need > available_cash:
        cash_warning = "estimated_net_buy_exceeds_available_cash"
    _bootstrap_log(
        "run cash trace_id=%s available=%.2f est_sell=%.2f est_buy=%.2f net_buy=%.2f warning=%s"
        % (
            trace_id,
            available_cash,
            estimated_sell_amount,
            estimated_buy_amount,
            net_cash_need,
            cash_warning,
        )
    )
    executable_sell_orders = [
        item for item in sell_orders if _is_trade_allowed(item.get("symbol"))
    ]
    executable_buy_orders = [
        item for item in buy_orders if _is_trade_allowed(item.get("symbol"))
    ]
    blocked_orders = [
        {
            "symbol": item.get("symbol"),
            "side": item.get("side"),
            "order_volume": item.get("order_volume"),
            "planned_price": item.get("planned_price"),
            "reason": "symbol_not_in_trade_whitelist",
        }
        for item in sell_orders + buy_orders
        if not _is_trade_allowed(item.get("symbol"))
    ]
    estimated_live_sell_amount = round(
        sum([_safe_float(item.get("estimated_amount")) for item in executable_sell_orders]),
        4,
    )
    estimated_live_buy_amount = round(
        sum([_safe_float(item.get("estimated_amount")) for item in executable_buy_orders]),
        4,
    )
    estimated_live_net_buy = round(
        max(estimated_live_buy_amount - estimated_live_sell_amount, 0.0),
        4,
    )
    executable_orders = executable_sell_orders + executable_buy_orders
    has_rebalance_demand = bool(executable_orders)
    has_deal_today = _same_calendar_day(latest_deal_at, now_obj)
    current_plan_fingerprint = _build_plan_fingerprint(executable_orders)
    last_submit_at = _parse_datetime(state.get("last_submit_at"))
    last_submit_plan_fingerprint = str(state.get("last_submit_plan_fingerprint") or "")
    last_submitted_order_count = _safe_int(state.get("last_submitted_order_count"))
    submit_cooldown_active = False
    submitted_today = False
    seconds_since_last_submit = None
    if last_submit_at is not None:
        seconds_since_last_submit = round(
            (now_obj - last_submit_at).total_seconds(),
            3,
        )
        if seconds_since_last_submit < SUBMIT_COOLDOWN_SECONDS:
            submit_cooldown_active = True
    if (
        BLOCK_REPEAT_SUBMIT_SAME_DAY
        and has_rebalance_demand
        and _same_calendar_day(last_submit_at, now_obj)
        and last_submitted_order_count > 0
    ):
        submitted_today = True
    if submitted_today and not force_flag:
        gate_reasons.append("already_submitted_today")
    if submit_cooldown_active and not force_flag:
        gate_reasons.append("submit_cooldown_within_%ss" % SUBMIT_COOLDOWN_SECONDS)
    if open_window_blocked:
        if has_rebalance_demand and not has_deal_today:
            _bootstrap_log(
                "run open window exempt trace_id=%s has_rebalance_demand=%s has_deal_today=%s latest_deal_at=%s"
                % (
                    trace_id,
                    has_rebalance_demand,
                    has_deal_today,
                    latest_deal_at.strftime("%Y-%m-%d %H:%M:%S") if latest_deal_at else None,
                )
            )
        else:
            gate_reasons.append("not_in_open_5m_window")
    _bootstrap_log(
        "run plan built trace_id=%s demand=%s sell=%s buy=%s exec_sell=%s exec_buy=%s blocked=%s submitted_today=%s cooldown=%s has_deal_today=%s fingerprint=%s"
        % (
            trace_id,
            has_rebalance_demand,
            len(sell_orders),
            len(buy_orders),
            len(executable_sell_orders),
            len(executable_buy_orders),
            len(blocked_orders),
            submitted_today,
            submit_cooldown_active,
            has_deal_today,
            current_plan_fingerprint,
        )
    )
    if gate_reasons:
        status = "blocked"
        _bootstrap_log("run blocked trace_id=%s reasons=%s" % (trace_id, gate_reasons), important=True)
    else:
        status = "planned"
        state["last_plan_at"] = _format_now()
        state["last_signal_date"] = signal_data.get("date")
        _bootstrap_log(
            "run planned trace_id=%s has_rebalance_demand=%s"
            % (trace_id, has_rebalance_demand)
        )
    submitted_orders = []
    if status == "planned" and has_rebalance_demand:
        _bootstrap_log(
            "submit start trace_id=%s exec_sell=%s exec_buy=%s est_live_sell=%.2f est_live_buy=%.2f"
            % (
                trace_id,
                len(executable_sell_orders),
                len(executable_buy_orders),
                estimated_live_sell_amount,
                estimated_live_buy_amount,
            )
        )
        submitted_orders = _submit_live_orders(
            ContextInfo,
            acct,
            acct_type,
            executable_sell_orders,
            executable_buy_orders,
        )
        if ENABLE_LIVE_TRADING:
            state["last_submit_at"] = _format_now()
            successful_submit_count = len(
                [row for row in submitted_orders if row.get("submitted")]
            )
            state["last_submitted_order_count"] = successful_submit_count
            if successful_submit_count > 0:
                status = "submitted"
                submitted_today = True
                state["last_submit_plan_fingerprint"] = current_plan_fingerprint
                state["last_successful_submit_at"] = state["last_submit_at"]
                _bootstrap_log(
                    "submit success trace_id=%s successful_submit_count=%s last_submit_at=%s"
                    % (trace_id, successful_submit_count, state.get("last_submit_at")),
                    important=True,
                )
            else:
                status = "submit_failed"
                _bootstrap_log(
                    "submit finished trace_id=%s with zero successful orders" % trace_id,
                    important=True,
                )
    elif status == "planned":
        _bootstrap_log("run no submit trace_id=%s because there is no rebalance demand" % trace_id)
    state["last_run_at"] = _format_now()
    state["last_status"] = status
    state["last_gate_reasons"] = gate_reasons
	# ==================== 【新增：持久化已完成标的】 ====================
    if newly_completed:
        updated_completed = list(completed_symbols | set(newly_completed))
        state["completed_symbols"] = sorted(updated_completed)
    # ====================================================================
    _save_state(state)
    snapshot_last_submit_at = _parse_datetime(state.get("last_submit_at")) or last_submit_at
    snapshot_last_submit_plan_fingerprint = str(
        state.get("last_submit_plan_fingerprint") or last_submit_plan_fingerprint
    )
    snapshot_last_submitted_order_count = _safe_int(state.get("last_submitted_order_count"))
    snapshot = {
        "status": status,
		"completed_symbols": state.get("completed_symbols", []),
        "generated_at": _format_now(),
        "force_trigger": force_flag,
        "account_id": acct,
        "account_type": acct_type,
        "signal_date": signal_data.get("date"),
        "signal_position_time": signal_data.get("position_time"),
        "signal_stock_count": _safe_int(signal_data.get("n_stocks")),
        "signal_path": signal_data.get("source_path"),
        "signal_stage_path": signal_data.get("signal_stage_path"),
        "signal_source_table": signal_source_table,
        "expected_signal_source_table": expected_signal_source_table,
        "signal_source_ok": signal_source_ok,
        "context_period": context_period,
        "expected_context_periods": EXPECTED_CONTEXT_PERIODS,
        "context_period_ok": context_period_ok,
        "profile_name": profile.get("profile_name"),
        "capital_limit": capital_limit,
        "min_lot": min_lot,
        "execution_price_policy": profile.get("execution_price_policy"),
        "gate": {
            "open_window_guard_enabled": ENABLE_OPEN_WINDOW_GUARD,
            "in_open_window": in_window,
            "open_window_start": OPEN_WINDOW_START,
            "open_window_end": OPEN_WINDOW_END,
            "latest_deal_at": latest_deal_at.strftime("%Y-%m-%d %H:%M:%S")
            if latest_deal_at
            else None,
            "has_deal_today": has_deal_today,
            "last_submit_at": snapshot_last_submit_at.strftime("%Y-%m-%d %H:%M:%S")
            if snapshot_last_submit_at
            else None,
            "seconds_since_last_submit": seconds_since_last_submit,
            "submit_cooldown_active": submit_cooldown_active,
            "submitted_today": submitted_today,
            "last_submitted_order_count": snapshot_last_submitted_order_count,
            "has_rebalance_demand": has_rebalance_demand,
            "current_plan_fingerprint": current_plan_fingerprint,
            "last_submit_plan_fingerprint": snapshot_last_submit_plan_fingerprint,
            "reasons": gate_reasons,
        },
        "account_summary": account_summary,
        "account_row_count": len(account_rows),
        "position_count": len(position_rows),
        "order_count": len(order_rows),
        "deal_count": len(deal_rows),
        "estimated_target_cost": estimated_target_cost,
        "rescale_ratio": round(rescale_ratio, 8),
        "estimated_sell_amount": estimated_sell_amount,
        "estimated_buy_amount": estimated_buy_amount,
        "estimated_net_buy_amount": net_cash_need,
        "estimated_live_sell_amount": estimated_live_sell_amount,
        "estimated_live_buy_amount": estimated_live_buy_amount,
        "estimated_live_net_buy_amount": estimated_live_net_buy,
        "cash_warning": cash_warning,
        "sell_orders": sell_orders,
        "buy_orders": buy_orders,
        "sell_order_count": len(sell_orders),
        "buy_order_count": len(buy_orders),
        "trade_allowed_symbols": TRADE_ALLOWED_SYMBOLS,
        "executable_sell_orders": executable_sell_orders,
        "executable_buy_orders": executable_buy_orders,
        "blocked_orders": blocked_orders,
        "executable_sell_order_count": len(executable_sell_orders),
        "executable_buy_order_count": len(executable_buy_orders),
        "sell_preview": _top_preview(sell_orders, PREVIEW_LIMIT),
        "buy_preview": _top_preview(buy_orders, PREVIEW_LIMIT),
        "target_preview": _top_preview(list(live_targets.values()), PREVIEW_LIMIT),
        "live_trading_enabled": ENABLE_LIVE_TRADING,
        "submitted_orders": submitted_orders,
    }
    _write_snapshot(snapshot)
    A.last_snapshot = snapshot
    _bootstrap_log(
        "run exit trace_id=%s status=%s snapshot=%s legacy_snapshot=%s"
        % (trace_id, status, SNAPSHOT_PATH, LEGACY_SNAPSHOT_PATH)
    )
    _log(
        "gate: in_window=%s latest_deal=%s last_submit=%s submit_cooldown=%s reasons=%s"
        % (
            in_window,
            snapshot["gate"]["latest_deal_at"],
            snapshot["gate"]["last_submit_at"],
            snapshot["gate"]["submit_cooldown_active"],
            gate_reasons,
        )
    )
    _log(
        "account rows=%s position rows=%s order rows=%s deal rows=%s"
        % (len(account_rows), len(position_rows), len(order_rows), len(deal_rows))
    )
    _log(
        "plan status=%s sell_count=%s buy_count=%s live_sell_count=%s live_buy_count=%s"
        % (
            status,
            len(sell_orders),
            len(buy_orders),
            len(executable_sell_orders),
            len(executable_buy_orders),
        )
    )
    _log(
        "amounts total_sell=%.2f total_buy=%.2f total_net_buy=%.2f live_sell=%.2f live_buy=%.2f live_net_buy=%.2f"
        % (
            estimated_sell_amount,
            estimated_buy_amount,
            net_cash_need,
            estimated_live_sell_amount,
            estimated_live_buy_amount,
            estimated_live_net_buy,
        )
    )
    if blocked_orders:
        _log("blocked_by_trade_whitelist=%s" % len(blocked_orders))
        if ENABLE_VERBOSE_RUNTIME_LOG:
            for item in blocked_orders[:5]:
                _log(
                    "blocked %s %s volume=%s reason=%s"
                    % (
                        item.get("side"),
                        item.get("symbol"),
                        _safe_int(item.get("order_volume")),
                        item.get("reason"),
                    )
                )
    if submitted_orders:
        success_count = len([row for row in submitted_orders if row.get("submitted")])
        _log(
            "submitted orders=%s success=%s"
            % (
                len(submitted_orders),
                success_count,
            )
        )
        if ENABLE_VERBOSE_RUNTIME_LOG or success_count != len(submitted_orders):
            for item in submitted_orders[:5]:
                _log(
                    "submit %s %s volume=%s ok=%s error=%s"
                    % (
                        item.get("side"),
                        item.get("symbol"),
                        _safe_int(item.get("order_volume")),
                        item.get("submitted"),
                        item.get("error"),
                    )
                )
    if cash_warning:
        _log("cash warning: %s" % cash_warning)
    if ENABLE_VERBOSE_RUNTIME_LOG:
        for item in snapshot["sell_preview"][:5]:
            _log(
                "sell plan %s volume=%s price=%.4f amount=%.2f current=%s target=%s"
                % (
                    item.get("symbol"),
                    _safe_int(item.get("order_volume")),
                    _safe_float(item.get("planned_price")),
                    _safe_float(item.get("estimated_amount")),
                    _safe_int(item.get("current_volume")),
                    _safe_int(item.get("target_volume")),
                )
            )
        for item in snapshot["buy_preview"][:5]:
            _log(
                "buy plan %s volume=%s price=%.4f amount=%.2f current=%s target=%s"
                % (
                    item.get("symbol"),
                    _safe_int(item.get("order_volume")),
                    _safe_float(item.get("planned_price")),
                    _safe_float(item.get("estimated_amount")),
                    _safe_int(item.get("current_volume")),
                    _safe_int(item.get("target_volume")),
                )
            )
    _log("snapshot path: %s" % SNAPSHOT_PATH)
def init(ContextInfo):
    trace_id = _next_trace_id("init")
    A.current_trace_id = trace_id
    _bootstrap_log("init enter trace_id=%s context=%s" % (trace_id, _context_debug(ContextInfo)))
    try:
        _bootstrap_log("init trace_id=%s loading signal/profile/account context" % trace_id)
        signal_data, holdings = _load_signal()
        acct, acct_type = _resolve_account(ContextInfo)
        _bootstrap_log(
            "init loaded trace_id=%s signal_date=%s holdings=%s resolved_account=%s resolved_type=%s"
            % (trace_id, signal_data.get("date"), len(holdings or {}), acct, acct_type)
        )
        A.acct = acct
        A.acct_type = acct_type
        _bootstrap_log("init trace_id=%s calling set_account" % trace_id)
        _try_set_account(ContextInfo, acct, acct_type)
        signal_symbols = sorted((holdings or {}).keys())
        _bootstrap_log(
            "init trace_id=%s merging universe count=%s preview=%s"
            % (trace_id, len(signal_symbols), _preview_values(signal_symbols, 10))
        )
        _merge_universe(ContextInfo, [BENCHMARK_SYMBOL] + signal_symbols)
        _log(
            "init done: trace_id=%s account=%s type=%s signal_date=%s symbols=%s"
            % (trace_id, acct, acct_type, signal_data.get("date"), len(signal_symbols))
        )
        _bootstrap_log(
            "init exit trace_id=%s account=%s type=%s universe_count=%s"
            % (trace_id, acct, acct_type, len(A.symbols))
        )
    except Exception:
        _bootstrap_log("init failed trace_id=%s:\n%s" % (trace_id, traceback.format_exc()), important=True)
        raise
def handlebar(ContextInfo):
    trace_id = _next_trace_id("handlebar")
    A.current_trace_id = trace_id
    _bootstrap_log("handlebar enter trace_id=%s context=%s" % (trace_id, _context_debug(ContextInfo)))
    try:
        is_last_bar = ContextInfo.is_last_bar()
        _bootstrap_log("handlebar trace_id=%s is_last_bar=%s" % (trace_id, is_last_bar))
        if not is_last_bar:
            _bootstrap_log("handlebar skip trace_id=%s reason=not_last_bar" % trace_id)
            return
    except Exception as exc:
        _bootstrap_log("handlebar trace_id=%s is_last_bar check failed: %s" % (trace_id, exc))
    elapsed = time.time() - A.last_run_ts
    if elapsed < MIN_RUN_INTERVAL_SECONDS:
        _bootstrap_log(
            "handlebar skip trace_id=%s reason=throttled elapsed=%.3f min_interval=%s"
            % (trace_id, elapsed, MIN_RUN_INTERVAL_SECONDS)
        )
        return
    A.last_run_ts = time.time()
    _bootstrap_log(
        "handlebar dispatch trace_id=%s run acct=%s acct_type=%s universe_count=%s"
        % (trace_id, A.acct, A.acct_type, len(A.symbols))
    )
    try:
        _run_rebalance(ContextInfo)
        _bootstrap_log(
            "handlebar run finished trace_id=%s snapshot_status=%s"
            % (trace_id, (A.last_snapshot or {}).get("status"))
        )
    except Exception:
        detail = traceback.format_exc()
        _bootstrap_log("handlebar run failed trace_id=%s:\n%s" % (trace_id, detail), important=True)
        _log("rebalance failed:\n%s" % detail)