"""The pure parts of the public-address limits: settings, client address,
the rate limiter and trust. No HTTP here."""

import pytest

from step2forge.limits import (
    InFlight,
    RateLimiter,
    Settings,
    client_address,
    is_trusted,
    normalise_client,
    time_limit_for,
)


def test_defaults_change_nothing():
    s = Settings.from_env({})
    assert (s.max_upload_bytes, s.rate_limit_per_hour, s.public_timeout_s) == (0, 0, 0)
    assert s.allowed_origins == ()
    assert (s.extract_timeout_s, s.max_concurrent) == (240, 2)
    assert (s.trusted_proxy_hops, s.trusted_token) == (0, "")


def test_env_is_parsed():
    s = Settings.from_env(
        {
            "STEP2FORGE_MAX_UPLOAD_MB": "100",
            "STEP2FORGE_RATE_LIMIT_PER_HOUR": "20",
            "STEP2FORGE_ALLOWED_ORIGINS": "https://loopforgelab.com, https://www.loopforgelab.com",
            "STEP2FORGE_PUBLIC_TIMEOUT_S": "60",
            "STEP2FORGE_MAX_QUEUED": "5",
            "STEP2FORGE_MAX_CONCURRENT_PER_CLIENT": "3",
            "STEP2FORGE_TRUSTED_PROXY_HOPS": "1",
            "EXTRACT_TIMEOUT_S": "7",
            "MAX_CONCURRENT_EXTRACTIONS": "3",
        }
    )
    assert s.max_upload_bytes == 100 * 1024 * 1024 and s.rate_limit_per_hour == 20
    assert s.allowed_origins == (
        "https://loopforgelab.com",
        "https://www.loopforgelab.com",
    )
    assert (s.public_timeout_s, s.trusted_proxy_hops) == (60, 1)
    assert (s.max_queued, s.max_concurrent_per_client) == (5, 3)
    assert (s.extract_timeout_s, s.max_concurrent) == (7, 3)


def test_origins_are_cleaned():
    s = Settings.from_env(
        {"STEP2FORGE_ALLOWED_ORIGINS": " https://a.example/ ,, https://b.example "}
    )
    assert s.allowed_origins == ("https://a.example", "https://b.example")


@pytest.mark.parametrize("value", ["abc", "-1", "1.5", ""])
def test_a_bad_number_fails_at_start_up_naming_the_variable(value):
    with pytest.raises(ValueError, match="STEP2FORGE_RATE_LIMIT_PER_HOUR"):
        Settings.from_env({"STEP2FORGE_RATE_LIMIT_PER_HOUR": value})


def test_forged_forwarded_for_does_not_change_the_address():
    assert client_address("10.0.0.1", "1.2.3.4, 203.0.113.9", hops=1) == "203.0.113.9"
    assert client_address("10.0.0.1", "203.0.113.9", hops=1) == "203.0.113.9"


def test_entries_are_stripped_and_hops_count_from_the_right():
    assert client_address("10.0.0.1", " a ,  b , c ", hops=2) == "b"


def test_without_trusted_hops_the_header_is_ignored():
    assert client_address("198.51.100.7", "1.2.3.4", hops=0) == "198.51.100.7"


def test_short_header_falls_back_to_the_peer():
    assert client_address("198.51.100.7", None, hops=1) == "198.51.100.7"
    assert client_address("198.51.100.7", "a", hops=2) == "198.51.100.7"
    assert client_address("198.51.100.7", " , ", hops=1) == "198.51.100.7"


def test_twenty_an_hour_then_a_wait_then_free_again():
    now = [0.0]
    rl = RateLimiter(20, clock=lambda: now[0])
    assert all(rl.check("a") is None for _ in range(20))
    assert rl.check("a") == 3600
    assert rl.check("b") is None, "another visitor is unaffected"
    now[0] = 3601
    assert rl.check("a") is None


def test_a_refused_request_is_not_a_hit():
    now = [0.0]
    rl = RateLimiter(1, window_s=100, clock=lambda: now[0])
    assert rl.check("a") is None
    now[0] = 60
    assert rl.check("a") == 40  # the oldest hit expires at 100
    now[0] = 101
    assert rl.check("a") is None, "the refusal at t=60 did not extend the wait"


def test_old_keys_are_forgotten():
    now = [0.0]
    rl = RateLimiter(5, window_s=10, clock=lambda: now[0], prune_every=4)
    for i in range(50):
        rl.check(f"visitor-{i}")
    assert rl.tracked_keys == 50
    now[0] = 11
    for _ in range(4):  # one prune pass is due after four checks
        rl.check("fresh")
    assert rl.tracked_keys == 1


def test_a_returning_key_with_an_expired_window_starts_clean():
    now = [0.0]
    rl = RateLimiter(1, window_s=10, clock=lambda: now[0], prune_every=10_000)
    rl.check("a")
    now[0] = 11
    assert rl.check("a") is None
    assert rl.tracked_keys == 1


def test_a_limiter_needs_a_positive_limit():
    with pytest.raises(ValueError):
        RateLimiter(0)


def test_trust_needs_a_configured_token():
    assert not is_trusted("", Settings.from_env({}))
    assert not is_trusted(None, Settings.from_env({}))
    s = Settings.from_env({"STEP2FORGE_TRUSTED_TOKEN": "s3cret"})
    assert is_trusted("s3cret", s) and not is_trusted("nope", s) and not is_trusted(None, s)
    assert not is_trusted("", s)


def test_a_non_ascii_header_does_not_crash_the_comparison():
    s = Settings.from_env({"STEP2FORGE_TRUSTED_TOKEN": "s3cret"})
    assert not is_trusted("s3crét", s)


def test_time_limit_is_shorter_for_everyone_but_the_trusted():
    s = Settings(extract_timeout_s=240, public_timeout_s=60)
    assert time_limit_for(s, trusted=False) == 60
    assert time_limit_for(s, trusted=True) == 240
    off = Settings(extract_timeout_s=240)
    assert time_limit_for(off, trusted=False) == 240
    longer = Settings(extract_timeout_s=30, public_timeout_s=60)
    assert time_limit_for(longer, trusted=False) == 30


@pytest.mark.parametrize("name", ["EXTRACT_TIMEOUT_S", "MAX_CONCURRENT_EXTRACTIONS"])
def test_zero_is_rejected_where_it_would_deadlock(name):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: "0"})


@pytest.mark.parametrize(
    ("given", "key"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("203.0.113.9:51234", "203.0.113.9"),
        ("[2001:db8:1:2:3:4:5:6]:443", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1%eth0", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("  Some-Proxy-Name  ", "some-proxy-name"),
        ("unknown", "unknown"),
        ("", ""),
    ],
)
def test_client_keys_are_normalised(given, key):
    assert normalise_client(given) == key


def test_two_addresses_in_one_v6_prefix_share_a_key():
    assert normalise_client("2001:db8:1:2::1") == normalise_client("2001:db8:1:2:ffff::9")
    assert normalise_client("2001:db8:1:3::1") != normalise_client("2001:db8:1:2::1")


@pytest.mark.parametrize("hostile", ["x" * 10_000, "\x00\xff", "[[[", "[:::", "1.2.3.4.5:6:7", "%"])
def test_client_supplied_text_never_raises_and_is_capped(hostile):
    assert len(normalise_client(hostile)) <= 64


def test_in_flight_counts_return_to_zero():
    f = InFlight()
    f.enter("a")
    f.enter("a")
    f.enter(None)
    assert (f.total, f.of("a"), f.of("b")) == (3, 2, 0)
    f.leave("a")
    f.leave(None)
    f.leave("a")
    assert (f.total, f.of("a")) == (0, 0)
