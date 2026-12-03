"""Unit tests for ml-auto-promote Lambda handler."""
import sys
import importlib
from pathlib import Path
from unittest.mock import patch, MagicMock

# Insert auto_promote path and import under a unique module name to avoid
# collision with test_aggregator.py which also imports a module named "handler".
_AUTO_PROMOTE_PATH = str(Path(__file__).parent.parent / "ml_auto_promote")
if _AUTO_PROMOTE_PATH not in sys.path:
    sys.path.insert(0, _AUTO_PROMOTE_PATH)

# Force a fresh load under a unique name so pytest collection order doesn't matter
if "ml_auto_promote_handler" not in sys.modules:
    spec = importlib.util.spec_from_file_location(
        "ml_auto_promote_handler",
        Path(__file__).parent.parent / "ml_auto_promote" / "handler.py",
    )
    _mod = importlib.util.module_from_spec(spec)
    sys.modules["ml_auto_promote_handler"] = _mod
    spec.loader.exec_module(_mod)

handler = sys.modules["ml_auto_promote_handler"]

GOOD_ARTIFACTS = [
    {"directional_accuracy": 0.56, "information_coefficient": 0.07, "hypothetical_sharpe": 1.5},
    {"directional_accuracy": 0.55, "information_coefficient": 0.06, "hypothetical_sharpe": 1.3},
]

BAD_ARTIFACTS = [
    {"directional_accuracy": 0.51, "information_coefficient": 0.03},
]


def _mock_get(artifacts):
    m = MagicMock()
    m.json.return_value = {"artifacts": artifacts}
    m.raise_for_status = MagicMock()
    return m


def _mock_post(promoted=None):
    """Backend answer to the promote request. ``promoted=None`` = an old backend
    that does not return a decision."""
    m = MagicMock()
    m.raise_for_status = MagicMock()
    body = {"status": "accepted"}
    if promoted is not None:
        body.update({"promoted": promoted, "promotion_status": "production" if promoted else "staging",
                     "reason": "all 11 gates pass" if promoted else "gates not passed"})
    m.json.return_value = body
    return m


def _mock_put():
    m = MagicMock()
    m.raise_for_status = MagicMock()
    return m


def _run(artifacts, post):
    with patch.object(handler.requests, "get", return_value=_mock_get(artifacts)), \
         patch.object(handler.requests, "post", return_value=post) as mock_post, \
         patch.object(handler.requests, "put", return_value=_mock_put()) as mock_put, \
         patch.object(handler, "CF_KV_NAMESPACE_ID", "ns123"), \
         patch.object(handler, "CF_API_TOKEN", "tok123"):
        result = handler.handler({"run_id": "run-1"}, None)
    return result, mock_post, mock_put


def test_handler_has_no_thresholds_of_its_own():
    assert not hasattr(handler, "DA_THRESHOLD") and not hasattr(handler, "IC_THRESHOLD")


def test_kv_pointer_written_only_when_backend_says_promoted():
    result, mock_post, mock_put = _run(GOOD_ARTIFACTS, _mock_post(promoted=True))
    assert result["promoted"] is True and result["staged"] is False
    assert mock_put.call_count == len(handler.HORIZONS)
    urls = [c[0][0] for c in mock_put.call_args_list]
    assert all(any(f"lstm_h{h}" in u for u in urls) for h in handler.HORIZONS)
    # the handler forwards the metrics; it does not decide
    assert mock_post.call_args.kwargs["json"]["avg_da"] == (0.56 + 0.55) / 2


def test_good_metrics_do_not_promote_when_backend_refuses():
    """Metrics above the old thresholds are not enough: the backend's 11-gate decision rules."""
    result, _, mock_put = _run(GOOD_ARTIFACTS, _mock_post(promoted=False))
    assert result["promoted"] is False and result["staged"] is True
    mock_put.assert_not_called()


def test_no_decision_in_response_means_not_promoted():
    result, _, mock_put = _run(GOOD_ARTIFACTS, _mock_post(promoted=None))
    assert result["promoted"] is False
    mock_put.assert_not_called()


def test_bad_metrics_follow_backend_decision_too():
    result, _, mock_put = _run(BAD_ARTIFACTS, _mock_post(promoted=False))
    assert result["promoted"] is False and result["staged"] is True
    mock_put.assert_not_called()


def test_no_run_id_returns_not_promoted():
    result = handler.handler({}, None)
    assert result["promoted"] is False
