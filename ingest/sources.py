"""Publisher and channel definitions from sources.toml, and publisher resolution."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from common.urls import host_of

SOURCES_PATH = Path(__file__).with_name("sources.toml")


@dataclass(frozen=True)
class Publisher:
    name: str
    kind: str
    hosts: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Channel:
    key: str
    name: str
    fetch_kind: str
    endpoint: str
    publisher: str | None
    lang: str
    purpose: str
    enabled: bool
    config: dict


@dataclass(frozen=True)
class Sources:
    publishers: tuple[Publisher, ...]
    channels: tuple[Channel, ...]
    publisher_by_host: dict[tuple[str, str], Publisher]


def split_host(entry: str) -> tuple[str, str]:
    host, _, prefix = entry.partition("/")
    return host.lower(), prefix.strip("/").lower()


def parse_sources(text: str) -> Sources:
    data = tomllib.loads(text)
    publishers = tuple(
        Publisher(
            name=raw["name"],
            kind=raw["kind"],
            hosts=tuple(split_host(entry) for entry in raw["hosts"]),
        )
        for raw in data.get("publisher", [])
    )
    publisher_by_host = _index_by_host(publishers)

    publisher_names = {publisher.name for publisher in publishers}
    channels = []
    channel_keys: set[str] = set()
    for raw in data.get("channel", []):
        channel = Channel(
            key=raw["key"],
            name=raw["name"],
            fetch_kind=raw["fetch_kind"],
            endpoint=raw["endpoint"],
            publisher=raw.get("publisher"),
            lang=raw["lang"],
            purpose=raw.get("purpose", "corpus"),
            enabled=raw.get("enabled", True),
            config=raw.get("config", {}),
        )
        if channel.key in channel_keys:
            raise ValueError(f"duplicate channel key {channel.key}")
        _validate_channel(channel, publisher_names)
        channel_keys.add(channel.key)
        channels.append(channel)
    return Sources(publishers=publishers, channels=tuple(channels), publisher_by_host=publisher_by_host)


def _index_by_host(publishers: tuple[Publisher, ...]) -> dict[tuple[str, str], Publisher]:
    publisher_by_host: dict[tuple[str, str], Publisher] = {}
    for publisher in publishers:
        for entry in publisher.hosts:
            if entry in publisher_by_host:
                raise ValueError(f"duplicate host entry {entry} in {publisher.name}")
            publisher_by_host[entry] = publisher
    return publisher_by_host


def _validate_channel(channel: Channel, publisher_names: set[str]) -> None:
    if channel.publisher is not None and channel.publisher not in publisher_names:
        raise ValueError(f"channel {channel.key} references unknown publisher {channel.publisher}")
    if "exclude_url" in channel.config:
        try:
            re.compile(channel.config["exclude_url"])
        except re.error as exc:
            raise ValueError(f"channel {channel.key} has an invalid exclude_url: {exc}") from exc
    if "feed_timezone" in channel.config:
        try:
            ZoneInfo(channel.config["feed_timezone"])
        # A name such as "America" is a directory of the zone database and raises an OSError.
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"channel {channel.key} has an invalid feed_timezone: {exc}") from exc


def load_sources(path: Path = SOURCES_PATH) -> Sources:
    return parse_sources(path.read_text(encoding="utf-8"))


def resolve_publisher(url: str, publisher_by_host: Mapping[tuple[str, str], Publisher]) -> Publisher:
    host = host_of(url)
    if not host:
        raise ValueError(f"no host in {url!r}")
    segments = urlsplit(url.strip()).path.strip("/").lower().split("/")
    for domain in _domains(host):
        publisher = _longest_prefix_publisher(domain, segments, publisher_by_host)
        if publisher is not None:
            return publisher
    return Publisher(name=host, kind="unknown", hosts=((host, ""),))


def _domains(host: str) -> list[str]:
    """The host and its parent domains, longest first, without the top-level domain unless the host is one label."""
    labels = host.split(".")
    return [".".join(labels[start:]) for start in range(max(len(labels) - 1, 1))]


def _longest_prefix_publisher(
    domain: str, segments: list[str], publisher_by_host: Mapping[tuple[str, str], Publisher]
) -> Publisher | None:
    """The publisher of the domain's entry with the longest path prefix that the URL's path segments start with."""
    best: Publisher | None = None
    best_depth = -1
    for (entry_host, prefix), publisher in publisher_by_host.items():
        if entry_host != domain:
            continue
        prefix_segments = prefix.split("/") if prefix else []
        if segments[: len(prefix_segments)] == prefix_segments and len(prefix_segments) > best_depth:
            best = publisher
            best_depth = len(prefix_segments)
    return best
