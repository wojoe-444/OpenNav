"""Coordinate validation in the OpenNav provider (offline; stub geocoder, no engine or data)."""
from __future__ import annotations

import pytest

from opennav.models import RouteRequest
from opennav.providers import ProviderError
from opennav.providers.opennav_local import OpenNavProvider, parse_latlon


class StubGeocoder:
    def __init__(self, hit=(40.0, -75.0)):
        self.hit = hit
        self.queries: list[str] = []

    def geocode(self, text):
        self.queries.append(text)
        return self.hit


@pytest.mark.parametrize("text, expected", [
    ("40.5,-75.25", (40.5, -75.25)),
    ("  40.5 ,  -75.25  ", (40.5, -75.25)),
    ("+40.5,+75.25", (40.5, 75.25)),
    ("0,0", (0.0, 0.0)),
    ("-0.0, 0", (0.0, 0.0)),
    ("90,180", (90.0, 180.0)),
    ("-90,-180", (-90.0, -180.0)),
    ("90, -180", (90.0, -180.0)),
])
def test_valid_pairs_accepted(text, expected):
    assert parse_latlon(text) == expected
    geocoder = StubGeocoder()
    assert OpenNavProvider(geocoder=geocoder).resolve(text) == expected
    assert geocoder.queries == []


@pytest.mark.parametrize("text", [
    "nan,0", "0,nan", "NaN,NaN", "inf,0", "0,-inf", "Infinity,1", "-infinity,-infinity",
    "90.0001,0", "-90.0001,0", "0,180.0001", "0,-180.0001", "91,0", "0,181", "1e3,0", "0,1e9",
])
def test_invalid_pairs_raise_and_never_reach_geocoder(text):
    geocoder = StubGeocoder()
    provider = OpenNavProvider(geocoder=geocoder)
    with pytest.raises(ProviderError, match="invalid coordinates"):
        parse_latlon(text)
    with pytest.raises(ProviderError):
        provider.resolve(text)
    assert geocoder.queries == []


def test_invalid_coordinates_never_reach_engine():
    provider = OpenNavProvider(geocoder=StubGeocoder())

    def boom(points):
        raise AssertionError("engine must not be loaded for invalid coordinates")

    provider.engine = boom
    for o, d in [("nan,0", "40,-75"), ("40,-75", "0,inf"), ("95,0", "40,-75"), ("40,-75", "0,200")]:
        with pytest.raises(ProviderError):
            provider.route(RouteRequest(origin=o, destination=d))


@pytest.mark.parametrize("text", [
    "1600 Main St, Springfield",
    "10 Downing Street, London, UK",
    "123, Elm Street",
    "Main St, 12",
    "40.5,-75.25,3",
    "40.5",
    "",
    ",",
])
def test_addresses_still_use_geocoder(text):
    assert parse_latlon(text) is None
    geocoder = StubGeocoder(hit=(1.0, 2.0))
    assert OpenNavProvider(geocoder=geocoder).resolve(text) == (1.0, 2.0)
    assert geocoder.queries == [text]


def test_unresolvable_address_still_reports_geocode_error():
    with pytest.raises(ProviderError, match="could not geocode"):
        OpenNavProvider(geocoder=StubGeocoder(hit=None)).resolve("Nowhere Rd, Atlantis")
