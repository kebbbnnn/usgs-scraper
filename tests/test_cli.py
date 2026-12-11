"""Unit tests for CLI argument parsing and proxy configuration."""
from __future__ import annotations

from usgs_scraper.cli import _parse_proxy, build_parser


def test_parse_proxy_handles_none_and_plain_server() -> None:
    assert _parse_proxy(None) is None
    assert _parse_proxy("socks5://127.0.0.1:1080") == {"server": "socks5://127.0.0.1:1080"}


def test_parse_proxy_extracts_embedded_credentials() -> None:
    assert _parse_proxy("socks5://alice:s%40cret@gate.example.com:1080") == {
        "server": "socks5://gate.example.com:1080",
        "username": "alice",
        "password": "s@cret",
    }


def test_build_parser_defaults() -> None:
    args = build_parser().parse_args([])
    assert args.feed == "2.5_day"
    assert args.format == "json"
    assert args.headed is False
    assert args.no_humanize is False
    assert args.no_dom is False
    assert args.no_detail is False
