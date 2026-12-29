FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY scripts/report.py scripts/report_html.py scripts/swing_watch.py scripts/collect_market_snapshot.py scripts/render_service.py scripts/backfill_history.py scripts/signal_feed.py scripts/line_notify.py scripts/close_feed.py ./scripts/
COPY watchlist.json candidates.json events.json ./
CMD ["python", "scripts/render_service.py"]
