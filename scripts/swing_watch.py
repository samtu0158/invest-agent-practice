"""Read-only swing review using verified product events, closing prices and institutional flow."""

from decimal import Decimal

STOCKFEEL = "https://www.stockfeel.com.tw/股票怎麼看-股票進場時機/"
CHIP_PAGES = {
    "TWSE": "https://www.twse.com.tw/zh/trading/foreign/t86.html",
    "TPEx": "https://www.tpex.org.tw/zh-tw/mainboard/trading/major-institutional/detail/day.html",
}


def assess_swing(history, net_shares, product_recent):
    """History is newest first and includes the reference session."""
    if len(history) < 11:
        return f"均線樣本 {len(history)}/11", "待補資料", "待補資料"

    closes = [Decimal(row[0]) for row in history]
    close, previous = closes[:2]
    ma5 = sum(closes[:5]) / 5
    ma10 = sum(closes[:10]) / 10
    ma5_up = ma5 > sum(closes[1:6]) / 5
    ma10_up = ma10 > sum(closes[1:11]) / 10
    prior_volume = Decimal(sum(row[1] for row in history[1:6])) / 5
    bias = (close / ma10 - 1) * 100
    technical = f"MA5 {ma5:.2f}｜MA10 {ma10:.2f}｜10 日乖離 {bias:+.2f}%"
    if not prior_volume or net_shares is None:
        return technical, "待補資料", "待補資料"

    volume = history[0][1]
    near_support = ma10 <= close <= ma10 * Decimal("1.02")
    pullback = close <= previous and volume < prior_volume
    entry = "續看"
    if product_recent and ma5_up and ma10_up and near_support and pullback and net_shares >= 0:
        entry = "進場候選，待確認止跌"

    exit_review = "未觸發"
    if close < ma10 and volume > prior_volume and net_shares < 0:
        exit_review = "跌破 10 日線且放量、法人賣超"
    elif net_shares < 0 and bias >= 5:
        exit_review = "正乖離偏大且法人賣超"
    return technical, entry, exit_review


def swing_lines(watchlist, events, db, today, chips, current_codes, quotes=None):
    from datetime import date, timedelta

    lower = (date.fromisoformat(today) - timedelta(days=14)).isoformat()
    lines = [
        "## 短線波段觀察", "",
        "產品公布後 14 個日曆日內納入進場評估。出場欄供已有持股時參考。"
        "部位上限、持有天數與停損金額待設定，估算小額損益時須扣除交易成本。", "",
        "| 公司 | 產品公布證據 | 技術面 | 三大法人淨買賣股數 | 進場觀察 | 出場觀察（若持有） |",
        "|---|---|---|---|---|---|",
    ]
    for stock in watchlist:
        code, market = stock["code"], stock["market"]
        launches = [
            item for item in events if item["code"] == code
            and item.get("event_type") == "product_launch"
            and item.get("source_grade") == "primary"
            and lower <= item["published"] <= today
        ]
        latest = max(launches, key=lambda item: item["published"], default=None)
        catalyst = f"{latest['published']} [公告]({latest['source']})" if latest else "觀察窗內無已標註公告"
        history = db.execute(
            "SELECT close, volume, day FROM quote WHERE code=? AND day<=? ORDER BY day DESC LIMIT 11",
            (code, today),
        ).fetchall()
        market_chips = chips.get(market, {})
        net = market_chips.get("net", {}).get(code) if market_chips.get("date") == today else None
        flow = f"{net:+,} [來源]({CHIP_PAGES[market]})" if isinstance(net, int) else "當日資料未取得"
        if code not in current_codes or not history or history[0][2] != today:
            technical, entry, exit_review = "當日收盤未取得", "待補資料", "待補資料"
        else:
            technical, entry, exit_review = assess_swing(
                history, net if isinstance(net, int) else None, bool(latest)
            )
        if quotes is not None:
            gaps = [gap for gap in (
                quotes[code]["quote_gap"],
                "當日法人待更新" if not isinstance(net, int) else None,
                f"均線樣本 {len(history)}/11" if len(history) < 11 else None,
            ) if gap]
            quotes[code].update(
                code=code, name=stock["name"], market=market, technical=technical,
                institutional_net_shares=net if isinstance(net, int) else None,
                institutional_date=market_chips.get("date"),
                entry=entry, exit=exit_review, reasons=[catalyst, technical, flow], gaps=gaps,
            )
        lines.append(
            f"| {code} {stock['name']} | {catalyst} | {technical} | {flow} | {entry} | {exit_review} |"
        )
    lines.extend([
        "",
        "試行規則採最近儲存的 11 筆收盤，缺跑可能造成交易日間隔。"
        "進場觀察用 5／10 日線上揚、收盤位於 10 日線上方 2% 內、回檔量縮及法人未淨賣出。"
        "出場觀察用跌破 10 日線放量且法人賣超，或 10 日正乖離達 5% 且法人賣超。"
        "量能比較採前五筆平均，籌碼採同日三大法人合計，券商分點尚未接入。"
        f" [股感策略參考]({STOCKFEEL})",
        "",
    ])
    return lines
