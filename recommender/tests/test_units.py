# SPDX-License-Identifier: AGPL-3.0-or-later
import math

import pytest

from jvm_vpa_recommender.units import format_cpu, format_memory, parse_cpu, parse_memory


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("500m", 0.5),
        ("250m", 0.25),
        ("1m", 0.001),
        ("0", 0.0),
        ("2", 2.0),
        ("0.5", 0.5),
        (".5", 0.5),
        ("1.5", 1.5),
        (" 100m ", 0.1),
        ("1e3m", 1.0),
        ("2e0", 2.0),
    ],
)
def test_parse_cpu(text, expected):
    assert parse_cpu(text) == pytest.approx(expected)


@pytest.mark.parametrize(
    "text", ["", "m", "abc", "1x", "-1", "-100m", "1.2.3", "1 m", "nan", "inf", "1Gi", "1e"]
)
def test_parse_cpu_rejects_bad_input(text):
    with pytest.raises(ValueError):
        parse_cpu(text)


@pytest.mark.parametrize("value", [None, 5, 0.5, b"1"])
def test_parse_rejects_non_strings(value):
    with pytest.raises(ValueError):
        parse_cpu(value)
    with pytest.raises(ValueError):
        parse_memory(value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1024", 1024),
        ("0", 0),
        ("1Ki", 1024),
        ("1Mi", 1024**2),
        ("1536Mi", 1536 * 1024**2),
        ("2Gi", 2 * 1024**3),
        ("1Ti", 1024**4),
        ("1Pi", 1024**5),
        ("1Ei", 1024**6),
        ("1k", 1000),
        ("1K", 1000),
        ("1M", 10**6),
        ("1G", 10**9),
        ("1T", 10**12),
        ("1P", 10**15),
        ("1E", 10**18),
        ("129e6", 129_000_000),
        ("1e3", 1000),
        ("1E3", 1000),
        ("1.5Gi", 1.5 * 1024**3),
        ("0.5Mi", 512 * 1024),
        ("12e-1", 1.2),
        ("1e+3", 1000),
        (" 64Mi ", 64 * 1024**2),
    ],
)
def test_parse_memory(text, expected):
    assert parse_memory(text) == pytest.approx(expected)


@pytest.mark.parametrize(
    "text",
    ["", "Mi", "abc", "1MB", "1mi", "-1Mi", "1..5Mi", "1 Mi", "nan", "inf", "1e", "1Gi2", "1e999"],
)
def test_parse_memory_rejects_bad_input(text):
    with pytest.raises(ValueError):
        parse_memory(text)


@pytest.mark.parametrize(
    ("cores", "expected"),
    [(0.25, "250m"), (0.5, "500m"), (0.001, "1m"), (2.0, "2"), (1.5, "1500m"), (0, "0")],
)
def test_format_cpu(cores, expected):
    assert format_cpu(cores) == expected


def test_format_cpu_rounds_to_millicores():
    assert format_cpu(0.2504) == "250m"
    assert format_cpu(0.2506) == "251m"
    assert format_cpu(0.29) == "290m"  # float noise (290.00000000000006) must not leak


@pytest.mark.parametrize("value", [-0.1, math.nan, math.inf])
def test_format_cpu_rejects_invalid(value):
    with pytest.raises(ValueError):
        format_cpu(value)


def test_format_memory_is_integer_bytes():
    assert format_memory(1024**3) == "1073741824"
    assert format_memory(1536 * 1024**2) == str(1536 * 1024**2)
    assert format_memory(0) == "0"


def test_format_memory_rounds_to_integer_bytes():
    assert format_memory(100.4) == "100"
    assert format_memory(100.6) == "101"


@pytest.mark.parametrize("value", [-1, math.nan, math.inf])
def test_format_memory_rejects_invalid(value):
    with pytest.raises(ValueError):
        format_memory(value)


@pytest.mark.parametrize("cores", [0.001, 0.01, 0.25, 0.333, 1.0, 2.0, 7.5])
def test_cpu_round_trip(cores):
    assert parse_cpu(format_cpu(cores)) == pytest.approx(round(cores, 3))


@pytest.mark.parametrize("num_bytes", [0, 1, 1024, 123456789, 1536 * 1024**2, 8 * 1024**3])
def test_memory_round_trip(num_bytes):
    assert parse_memory(format_memory(num_bytes)) == num_bytes
