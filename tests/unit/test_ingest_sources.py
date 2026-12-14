"""Tests for sources.toml loading and validation."""

from __future__ import annotations

import pytest

from ingest.sources import load_sources, parse_sources, split_host


def test_repository_sources_toml_is_valid() -> None:
    sources = load_sources()
    assert sources.channels and sources.publishers


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ('{ exclude_url = "(unclosed" }', "invalid exclude_url"),
        ('{ feed_timezone = "Pacific/Nowhere" }', "invalid feed_timezone"),
        ('{ feed_timezone = "America" }', "invalid feed_timezone"),
    ],
)
def test_invalid_channel_config_is_rejected(config: str, message: str) -> None:
    text = (
        '[[channel]]\nkey = "x"\nname = "X"\nfetch_kind = "feed"\nendpoint = "https://x.example/feed"\n'
        f'lang = "en"\nconfig = {config}\n'
    )
    with pytest.raises(ValueError, match=message):
        parse_sources(text)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("techcrunch.com", ("techcrunch.com", "")),
        ("huggingface.co/Qwen", ("huggingface.co", "qwen")),
        ("GitHub.com/a/B/", ("github.com", "a/b")),
    ],
)
def test_split_host(entry: str, expected: tuple[str, str]) -> None:
    assert split_host(entry) == expected


_PUBLISHER = '[[publisher]]\nname = "P"\nkind = "media"\nhosts = ["p.com"]\n'


def _channel(key: str, publisher: str = "P") -> str:
    return (
        f'[[channel]]\nkey = "{key}"\nname = "n"\nfetch_kind = "feed"\n'
        f'endpoint = "https://p.com/feed"\npublisher = "{publisher}"\nlang = "en"\n'
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_PUBLISHER + _channel("a") + _channel("a"), "duplicate channel key"),
        (_PUBLISHER + _channel("a", publisher="Q"), "unknown publisher"),
        (
            _PUBLISHER + '[[publisher]]\nname = "Q"\nkind = "media"\nhosts = ["P.com/"]\n',
            "duplicate host entry",
        ),
        ('[[publisher]]\nname = "P"\nkind = "media"\nhosts = ["p.com/x", "p.com/X/"]\n', "duplicate host entry"),
    ],
)
def test_parse_sources_rejects_invalid_definitions(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_sources(text)


def test_parse_sources_accepts_same_host_with_different_prefixes() -> None:
    sources = parse_sources(
        _PUBLISHER + '[[publisher]]\nname = "Q"\nkind = "media"\nhosts = ["p.com/q"]\n' + _channel("a")
    )
    assert sources.publisher_by_host[("p.com", "q")].name == "Q"
    assert sources.channels[0].publisher == "P"
