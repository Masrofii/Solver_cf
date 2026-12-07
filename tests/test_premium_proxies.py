from __future__ import annotations

from gologin_farm.premium_proxies import PremiumProxyScraper


def _scraper() -> PremiumProxyScraper:
    return PremiumProxyScraper(
        {
            "paths": {"storage_dir": "storage"},
            "proxy": {"premium_scrape": {"enabled": True, "check_gologin": False}},
        }
    )


def test_parse_hostport_auth_list():
    text = (
        "us.proxy.example.com:10000:geonode_abc-type-residential:secret-1\n"
        "ca.proxy.example.com:8080:user2:secret-2\n"
        "not a proxy line\n"
    )
    items = PremiumProxyScraper._parse_payload(text, "seed.txt")
    assert ("http", "geonode_abc-type-residential:secret-1@us.proxy.example.com:10000") in items
    assert ("http", "user2:secret-2@ca.proxy.example.com:8080") in items
    assert len(items) == 2


def test_parse_email_pipe_auth_list():
    text = "someone@example.com|us-free-proxy.example.net:59781:user3:s3cret\n"
    items = PremiumProxyScraper._parse_payload(text, "farmed.txt")
    assert items == [("http", "user3:s3cret@us-free-proxy.example.net:59781")]


def test_parse_url_auth_list():
    text = "http://spin41d9jo:ogvOUo08a8Dp@isp.decodo.com:10009\n"
    items = PremiumProxyScraper._parse_payload(text, "alive.txt")
    assert items == [("http", "spin41d9jo:ogvOUo08a8Dp@isp.decodo.com:10009")]


def test_parse_url_auth_list_with_utf8_bom():
    text = "\ufeffhttp://spin41d9jo:ogvOUo08a8Dp@isp.decodo.com:10009\n"
    items = PremiumProxyScraper._parse_payload(text, "alive.txt")
    assert items == [("http", "spin41d9jo:ogvOUo08a8Dp@isp.decodo.com:10009")]


def test_parse_auth_line_does_not_also_yield_bare_hostport():
    text = "commandor-pl:secret@127.0.0.1:18081\n"
    items = PremiumProxyScraper._parse_payload(text, "premium_seeds.txt")
    assert items == [("http", "commandor-pl:secret@127.0.0.1:18081")]


def test_format_line_tags_residential():
    line = PremiumProxyScraper._format_line(
        "http", "user:pass@proxy.example.com:8080"
    )
    assert line == "resi|proxy.example.com|8080|user|pass"


def test_format_line_tags_datacenter():
    line = PremiumProxyScraper._format_line(
        "http", "user:pass@proxy.example.com:8080", "dc"
    )
    assert line == "dc|proxy.example.com|8080|user|pass"


def test_risk_score_rejects_hosting_but_not_proxy_flag_alone():
    scraper = _scraper()
    # Every proxy exit is usually flagged by ip-api; that alone must not
    # disqualify an otherwise residential-looking exit.
    score, flagged, hosting, _ = scraper._score(
        {"status": "success", "proxy": True, "hosting": False}
    )
    assert flagged and not hosting
    assert score < scraper.max_risk_score

    score, flagged, hosting, _ = scraper._score(
        {"status": "success", "proxy": True, "hosting": True}
    )
    assert flagged and hosting
    assert score > scraper.max_risk_score

    score, flagged, hosting, _ = scraper._score(
        {"status": "success", "proxy": False, "hosting": False, "mobile": True}
    )
    assert not flagged and not hosting
    assert score == 0


def test_explicit_empty_sources_disables_defaults():
    scraper = PremiumProxyScraper(
        {
            "paths": {"storage_dir": "storage"},
            "proxy": {"premium_scrape": {"enabled": True, "sources": []}},
        }
    )
    assert scraper.sources == []


def test_trusted_gologin_probe_can_be_disabled():
    scraper = PremiumProxyScraper(
        {
            "paths": {"storage_dir": "storage"},
            "proxy": {
                "premium_scrape": {
                    "enabled": True,
                    "check_gologin": True,
                    "check_gologin_trusted": False,
                }
            },
        }
    )
    assert scraper.check_gologin is True
    assert scraper.check_gologin_trusted is False
