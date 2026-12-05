from pathlib import Path
from services.irrigation_store import MAX_FAILED_ATTEMPTS
from services.irrigation_service import notification


def test_retry_budget_and_original_timestamp():
    assert MAX_FAILED_ATTEMPTS == 11
    msg = notification('Tent', {'type':'started', 'occurred_at':1794560400}, now=1794560520)
    assert 'Nachträglich' in msg['message']
    assert '2026' in msg['message']
    assert msg['_occurred_at'] == 1794560400


def test_outbox_keeps_terminal_rows_and_checks_expiry():
    source = (Path(__file__).resolve().parents[1] / 'api/services/irrigation_store.py').read_text()
    assert 'sent_at IS NULL AND discarded_at IS NULL AND expires_at>NOW()' in source
    assert 'FOR UPDATE SKIP LOCKED' in source
    assert 'DELETE FROM irrigation_notifications' not in source
    assert 'DELETE FROM irrigation_events' not in source
    assert "INTERVAL '60 minutes'" in source
