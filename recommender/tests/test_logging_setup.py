# SPDX-License-Identifier: AGPL-3.0-or-later
import io
import json
import logging
from datetime import datetime, timedelta

import pytest

from jvm_vpa_recommender.logging_setup import JsonFormatter, configure_logging, log_event


@pytest.fixture(autouse=True)
def _restore_root():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def _ours():
    return [h for h in logging.getLogger().handlers if isinstance(h.formatter, JsonFormatter)]


def _capture(level="DEBUG"):
    configure_logging(level)
    stream = io.StringIO()
    (handler,) = _ours()
    handler.setStream(stream)
    return stream


def _lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_log_event_emits_json_line_with_core_and_extra_fields():
    stream = _capture()
    log_event(logging.getLogger("x.y"), logging.INFO, "decision", vpa="ns/a", gc=1.5)
    (rec,) = _lines(stream)
    assert rec["level"] == "INFO"
    assert rec["logger"] == "x.y"
    assert rec["event"] == "decision"
    assert rec["vpa"] == "ns/a"
    assert rec["gc"] == 1.5


def test_timestamp_is_utc_iso8601():
    stream = _capture()
    log_event(logging.getLogger("t"), "INFO", "e")
    ts = datetime.fromisoformat(_lines(stream)[0]["ts"])
    assert ts.utcoffset() == timedelta(0)


def test_level_may_be_given_as_name():
    stream = _capture()
    log_event(logging.getLogger("t"), "warning", "e")
    assert _lines(stream)[0]["level"] == "WARNING"


def test_level_filtering():
    stream = _capture("WARNING")
    log_event(logging.getLogger("t"), logging.INFO, "hidden")
    log_event(logging.getLogger("t"), logging.ERROR, "shown")
    assert [r["event"] for r in _lines(stream)] == ["shown"]


def test_exception_is_serialized_under_exc():
    stream = _capture()
    logger = logging.getLogger("t")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.exception("failed")
    rec = _lines(stream)[0]
    assert rec["event"] == "failed"
    assert "RuntimeError: boom" in rec["exc"]


def test_plain_logging_call_uses_message_as_event():
    stream = _capture()
    logging.getLogger("t").info("hello %s", "world")
    assert _lines(stream)[0]["event"] == "hello world"


def test_non_serializable_fields_fall_back_to_repr():
    stream = _capture()
    log_event(logging.getLogger("t"), "INFO", "e", obj={1, 2}, other=object)
    rec = _lines(stream)[0]
    assert rec["obj"] == repr({1, 2})
    assert rec["other"] == repr(object)


def test_extra_fields_do_not_override_core_fields():
    stream = _capture()
    clash = {"level": "bogus", "logger": "bogus", "event": "bogus", "ts": "x"}
    log_event(logging.getLogger("t"), "INFO", "e", **clash)
    rec = _lines(stream)[0]
    assert rec["level"] == "INFO"
    assert rec["logger"] == "t"
    assert rec["event"] == "e"
    assert rec["ts"] != "x"


def test_configure_logging_is_idempotent():
    configure_logging("INFO")
    configure_logging("DEBUG")
    assert len(_ours()) == 1
    assert logging.getLogger().level == logging.DEBUG


def test_configure_logging_invalid_level():
    with pytest.raises(ValueError, match="nope"):
        configure_logging("nope")


def test_configure_logging_accepts_lowercase():
    configure_logging("debug")
    assert logging.getLogger().level == logging.DEBUG


def test_handler_writes_to_stdout_by_default(capsys):
    configure_logging("INFO")
    log_event(logging.getLogger("t"), "INFO", "e")
    out = capsys.readouterr().out
    assert json.loads(out.splitlines()[0])["event"] == "e"
