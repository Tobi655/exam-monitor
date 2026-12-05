import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import monitor as m

PAGE = """
<html><body>
<header><a href="/home">Home page of the portal website</a></header>
<div class="notices"><ul>
  <li><a href="/files/mht-cet-2027-schedule.pdf?utm_source=x">NEW MHT-CET 2027 Schedule Released (240 KB)</a></li>
  <li><a href="/files/nursing-cap.pdf">B.Sc Nursing CAP Round 1 Notice</a></li>
  <li><a href="javascript:void(0)">Counselling helpline notice for candidates</a></li>
  <li><a href="/files/unrelated.pdf">Tender for canteen services</a></li>
  <li><a href="/files/nursing-cap.pdf#top">B.Sc Nursing CAP Round 1 Notice</a></li>
</ul></div>
<p class="updated">Last updated: 03-11-2026 10:41:22</p>
<footer><a href="/privacy">Privacy policy and terms of use</a></footer>
</body></html>
"""

SITE = {"id": "cetcell", "url": "https://cetcell.example.org/notices/",
        "item": ".notices li a",
        "tags": {"mht-cet": "(?i)mht[\\s-]*cet", "bsc-nursing": "(?i)nursing"}}


def test_norm_title_strips_badges_and_sizes():
    assert m.norm_title("NEW  MHT-CET 2027 Schedule (240 KB) ") == "MHT-CET 2027 Schedule"
    assert m.norm_title("Result declared NEW") == "Result declared"


def test_canon_url_drops_tracking_and_fragments():
    assert m.canon_url("https://X.org/a.pdf?utm_source=a&b=2#frag") == "https://x.org/a.pdf?b=2"
    assert m.canon_url("javascript:void(0)") is None


def test_extract_scopes_routes_and_dedups():
    items = m.extract(PAGE, SITE)
    titles = [i["title"] for i in items]
    assert "MHT-CET 2027 Schedule Released" in titles
    assert titles.count("B.Sc Nursing CAP Round 1 Notice") == 1      # #top duplicate collapsed
    assert not any("Privacy" in t or "Home page" in t for t in titles)  # header/footer ignored
    assert not any("Tender" in t for t in titles)                      # no tag match -> dropped
    assert not any("Last updated" in t for t in titles)                # timestamp never enters
    assert items[0]["tags"] == ["mht-cet"]


def test_fingerprint_stable_across_timestamp_and_utm_changes():
    a = m.extract(PAGE, SITE)
    b = m.extract(PAGE.replace("10:41:22", "11:59:59").replace("utm_source=x", "utm_source=y"), SITE)
    assert [i["fingerprint"] for i in a] == [i["fingerprint"] for i in b]


def test_new_notice_changes_only_new_fingerprint():
    a = {i["fingerprint"] for i in m.extract(PAGE, SITE)}
    page2 = PAGE.replace("<ul>", '<ul><li><a href="/files/new.pdf">MHT-CET 2027 Admit Card Out</a></li>')
    b = {i["fingerprint"] for i in m.extract(page2, SITE)}
    assert len(b - a) == 1 and a <= b


def test_exclude_regex():
    site = {**SITE, "exclude": "(?i)schedule"}
    assert not any("Schedule" in i["title"] for i in m.extract(PAGE, site))


def test_looks_blocked():
    assert m.looks_blocked(403, "")
    assert m.looks_blocked(200, "<title>Just a moment...</title>")
    assert not m.looks_blocked(200, "<html><title>Notices</title></html>")


def test_build_messages_splits_and_escapes():
    rows = [{"id": i, "title": f"Notice <{i}> & more " + "x" * 200,
             "url": f"https://a.org/{i}.pdf?a=1&b=2", "tags": ["t"]} for i in range(40)]
    msgs = m.build_messages("Site <A>", rows)
    assert len(msgs) > 1
    assert all(len(text) < 4096 for text, _ in msgs)
    assert sum(len(ids) for _, ids in msgs) == 40
    assert "&lt;" in msgs[0][0] and "&amp;" in msgs[0][0]


def test_suggest_selectors_finds_notice_list():
    found = m.suggest_selectors(PAGE)
    assert found and "notices" in found[0][0] and found[0][1] >= 3


def test_select_sites_filters_by_tier_only_runner_and_enabled():
    sites = [
        {"id": "jeemain", "enabled": True, "tier": "fast"},
        {"id": "cetcell", "enabled": True, "tier": "fast"},
        {"id": "cuet", "enabled": True},                        # defaults to normal
        {"id": "viteee", "enabled": True, "tier": "normal"},
        {"id": "disabled_fast", "enabled": False, "tier": "fast"},
        {"id": "india_fast", "enabled": True, "tier": "fast", "runner": "india"},
    ]
    assert [s["id"] for s in m.select_sites(sites, runner="cloud", tier="fast")] == ["jeemain", "cetcell"]
    assert [s["id"] for s in m.select_sites(sites, runner="cloud", tier="normal")] == ["cuet", "viteee"]
    assert [s["id"] for s in m.select_sites(sites, runner="cloud")] == ["jeemain", "cetcell", "cuet", "viteee"]
    assert [s["id"] for s in m.select_sites(sites, runner="cloud", only={"cuet", "jeemain"})] == ["jeemain", "cuet"]
    assert [s["id"] for s in m.select_sites(sites, runner="india", tier="fast")] == ["india_fast"]
