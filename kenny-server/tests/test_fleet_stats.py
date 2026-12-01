"""Fleet-wide aggregation for the Overview dashboard.

Covers the pure aggregation functions in ``fleet_stats`` against synthetic
multi-agent snapshots, and the ``/api/fleet/overview`` + ``/api/fleet/trend``
routes end-to-end via the dashboard test harness.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from functools import partial

import pytest
from starlette.testclient import TestClient

from kenny_server import fleet_stats
from kenny_server.main import build_app
from kenny_server.tools import build_health

NOW = datetime(2026, 6, 7, tzinfo=timezone.utc)


def _agent(agent_id: str, snapshot: dict | None, *, online: bool = True, meta: dict | None = None) -> dict:
    """Build the agent record the web layer hands to the aggregator."""

    return {
        "agent_id": agent_id,
        "online": online,
        "meta": meta or {},
        "snapshot": snapshot,
        "health": build_health(snapshot),
        "collected_at": "2026-06-07T00:00:00Z",
    }


def _fleet() -> list[dict]:
    """Three diverse hosts: one healthy desktop, one warn laptop, one crit host."""

    healthy = {
        "disk": {"status": "ok", "summary": "C: 40% full", "volumes": [{"mount": "C:", "percent_used": 40}]},
        "memory": {"status": "ok", "summary": "ok", "percent_used": 35, "total_bytes": 16 * 1024**3},
        "os_support": {"status": "ok", "summary": "Win 11", "name": "Windows 11", "version": "23H2", "build": "22631"},
        "defender": {"status": "ok", "summary": "ok", "realtime_protection": True},
        "firewall": {"status": "ok", "summary": "ok", "profiles": [{"name": "Domain", "enabled": True}]},
        "encryption": {"status": "ok", "summary": "ok", "volumes": [{"mount": "C:", "protection_status": 1, "encryption_percent": 100}]},
        "reliability": {"status": "ok", "summary": "ok", "recent_crashes": 1, "stability_index": 9.2},
        "uptime": {"status": "ok", "summary": "ok", "uptime_secs": 3 * 86400},
    }
    warn_laptop = {
        "disk": {"status": "warn", "summary": "C: 88% full", "volumes": [{"mount": "C:", "percent_used": 88}]},
        "memory": {"status": "ok", "summary": "ok", "percent_used": 50, "total_bytes": 8 * 1024**3},
        "os_support": {"status": "ok", "summary": "Win 11", "name": "Windows 11", "version": "23H2", "build": "22631"},
        "battery": {"status": "ok", "summary": "ok", "present": True, "charge_percent": 72, "health_percent": 80},
        "defender": {"status": "ok", "summary": "ok", "realtime_protection": True},
        "firewall": {"status": "warn", "summary": "public off", "profiles": [{"name": "Public", "enabled": False}]},
        "app_updates": {"status": "warn", "summary": "3 updates", "available": 3},
        "reboot_pending": {"status": "warn", "summary": "reboot", "pending": True, "reasons": ["WindowsUpdate"]},
        "reliability": {"status": "ok", "summary": "ok", "recent_crashes": 4},
        "uptime": {"status": "ok", "summary": "ok", "uptime_secs": 10 * 86400},
    }
    crit_host = {
        "disk": {"status": "crit", "summary": "C: 97% full", "volumes": [{"mount": "C:", "percent_used": 97}]},
        "memory": {"status": "crit", "summary": "97%", "percent_used": 97, "total_bytes": 8 * 1024**3},
        "os_support": {"status": "ok", "summary": "Win 10", "name": "Windows 10", "version": "22H2", "build": "19045"},
        "defender": {"status": "crit", "summary": "off", "enabled": False, "realtime_protection": False},
        "encryption": {"status": "ok", "summary": "off", "volumes": [{"mount": "C:", "protection_status": 0}]},
        "win_update": {"status": "warn", "summary": "1 failed", "recent": [{"kb": "KB5039211", "result": "failed"}]},
        "defender_quarantine": {"status": "warn", "summary": "1", "items": [{"name": "EICAR"}]},
        "app_updates": {"status": "warn", "summary": "5 updates", "available": 5},
        "reliability": {"status": "ok", "summary": "ok", "recent_crashes": 22},
        "uptime": {"status": "ok", "summary": "ok", "uptime_secs": 40 * 86400},
    }
    return [
        _agent("desktop-1", healthy, meta={"hostname": "DESKTOP-1"}),
        _agent("laptop-1", warn_laptop),
        _agent("crit-1", crit_host, online=False),
    ]


def _linux_server(agent_id: str = "server-1", *, os_support: dict | None = None) -> dict:
    """A headless, batteryless Linux host (no Windows-only telemetry)."""

    snap: dict = {
        "disk": {"status": "ok", "summary": "/ 30% full", "volumes": [{"mount": "/", "percent_used": 30}]},
        "memory": {"status": "ok", "summary": "ok", "percent_used": 40, "total_bytes": 32 * 1024**3},
        "uptime": {"status": "ok", "summary": "ok", "uptime_secs": 100 * 86400},
    }
    if os_support is not None:
        snap["os_support"] = os_support
    return _agent(agent_id, snap, meta={"os": "linux"})


def test_os_inventory_buckets_linux_agent_without_telemetry():
    # No os_support telemetry -> bucket by the declared OS family, never "Windows".
    out = fleet_stats.aggregate_overview(_fleet() + [_linux_server()], now=NOW)
    labels = {s["label"]: s["value"] for s in out["os"]["segments"]}
    assert labels.get("Linux") == 1
    assert "Unknown" not in labels


def test_os_inventory_uses_linux_os_support_name():
    fleet = [_linux_server(os_support={"status": "ok", "summary": "Ubuntu", "name": "Ubuntu", "version": "24.04"})]
    out = fleet_stats.aggregate_overview(fleet, now=NOW)
    assert {s["label"] for s in out["os"]["segments"]} == {"Ubuntu 24.04"}


def test_device_mix_linux_batteryless_is_server():
    out = fleet_stats.aggregate_overview(_fleet() + [_linux_server()], now=NOW)
    dev = {s["label"]: s["value"] for s in out["device"]["segments"]}
    assert dev.get("Server") == 1
    # Batteryless *Windows* hosts still bucket as Desktop.
    assert dev.get("Desktop") == 2
    assert dev.get("Laptop") == 1


def test_security_posture_marks_linux_na_not_unknown():
    out = fleet_stats.aggregate_overview(_fleet() + [_linux_server()], now=NOW)
    metrics = {m["key"]: m for m in out["posture"]["metrics"]}
    for key in ("encryption", "defender_realtime", "firewall"):
        m = metrics[key]
        assert m["na"] == 1
        assert [x["agent_id"] for x in m["members_na"]] == ["server-1"]
    # The Linux host is excluded, so the Windows unknown counts are unchanged.
    assert metrics["encryption"]["unknown"] == 1


def test_overview_top_level_counts():
    out = fleet_stats.aggregate_overview(_fleet(), now=NOW)
    assert out["agent_count"] == 3
    assert out["online_count"] == 2


def test_health_mix_donut():
    out = fleet_stats.aggregate_overview(_fleet(), now=NOW)
    seg = {s["key"]: s["value"] for s in out["health"]["segments"]}
    # one ok (healthy desktop), one warn (laptop), one crit (crit-1)
    assert seg == {"ok": 1, "warn": 1, "crit": 1}
    # the crit segment's members drill down to the offending host
    crit_seg = next(s for s in out["health"]["segments"] if s["key"] == "crit")
    assert [m["agent_id"] for m in crit_seg["members"]] == ["crit-1"]


def test_kpis_action_totals_and_members():
    kpis = {k["key"]: k for k in fleet_stats.aggregate_overview(_fleet(), now=NOW)["kpis"]}
    assert kpis["online"]["value"] == 2 and kpis["online"]["suffix"] == "/ 3"
    assert kpis["reboot"]["value"] == 1
    assert [m["agent_id"] for m in kpis["reboot"]["members"]] == ["laptop-1"]
    # open app updates is a sum (3 + 5) with per-host drill-down
    assert kpis["app_updates"]["value"] == 8
    assert {m["agent_id"] for m in kpis["app_updates"]["members"]} == {"laptop-1", "crit-1"}
    assert kpis["failed_updates"]["value"] == 1
    assert kpis["quarantine"]["value"] == 1


def test_kpis_carry_severity():
    """Kpi.severity (frozen contract) is a display label off the same count,
    not a new threshold: nonzero -> at least warn, some counts (failed
    updates, quarantine) -> crit."""

    kpis = {k["key"]: k for k in fleet_stats.aggregate_overview(_fleet(), now=NOW)["kpis"]}
    assert kpis["reboot"]["severity"] == "warn"  # 1 pending
    assert kpis["failed_updates"]["severity"] == "crit"
    assert kpis["quarantine"]["severity"] == "crit"
    assert kpis["disk_forecast"]["severity"] == "ok"  # none filling in this fixture


def test_section_severity_sorted_with_drilldown():
    rows = fleet_stats.aggregate_overview(_fleet(), now=NOW)["sections"]["rows"]
    by_section = {r["section"]: r for r in rows}
    # disk has both a warn (laptop) and a crit (crit-1)
    assert by_section["disk"]["warn"] == 1 and by_section["disk"]["crit"] == 1
    assert [m["agent_id"] for m in by_section["disk"]["members_crit"]] == ["crit-1"]
    # crit-heavy sections sort ahead of warn-only ones
    severities = [(r["crit"], r["warn"]) for r in rows]
    assert severities == sorted(severities, reverse=True)


def test_os_and_device_inventory():
    out = fleet_stats.aggregate_overview(_fleet(), now=NOW)
    os_seg = {s["label"]: s["value"] for s in out["os"]["segments"]}
    assert os_seg == {"Windows 11 23H2": 2, "Windows 10 22H2": 1}
    dev = {s["label"]: s["value"] for s in out["device"]["segments"]}
    # only laptop-1 reports a present battery
    assert dev == {"Laptop": 1, "Desktop": 2}


def test_security_posture_compliance_counts():
    metrics = {m["key"]: m for m in fleet_stats.aggregate_overview(_fleet(), now=NOW)["posture"]["metrics"]}
    enc = metrics["encryption"]
    assert enc["compliant"] == 1 and enc["noncompliant"] == 1 and enc["unknown"] == 1
    assert [m["agent_id"] for m in enc["members_noncompliant"]] == ["crit-1"]
    fw = metrics["firewall"]
    assert fw["compliant"] == 1 and fw["noncompliant"] == 1


def test_top_metrics_ranked():
    top = {m["key"]: m for m in fleet_stats.aggregate_overview(_fleet(), now=NOW)["top"]["metrics"]}
    disk = top["disk"]["entries"]
    assert [e["agent_id"] for e in disk] == ["crit-1", "laptop-1", "desktop-1"]
    assert disk[0]["value"] == 97
    crashes = top["crashes"]["entries"]
    assert crashes[0]["agent_id"] == "crit-1" and crashes[0]["value"] == 22


def test_sankey_nodes_and_links():
    sankey = fleet_stats.aggregate_overview(_fleet(), now=NOW)["sankey"]
    kinds = {n["name"]: n["kind"] for n in sankey["nodes"]}
    assert kinds["Critical"] == "crit" and kinds["Warning"] == "warn"
    # a host->severity link exists for the crit host's crit sections
    crit_link = next(lk for lk in sankey["links"] if lk["source"] == "crit-1" and lk["target"] == "Critical")
    assert crit_link["value"] >= 1
    # every link carries member observations for drill-down
    assert all("members" in lk and lk["members"] for lk in sankey["links"])


def test_overview_handles_agent_without_snapshot():
    agents = _fleet() + [_agent("new-pc", None)]
    out = fleet_stats.aggregate_overview(agents, now=NOW)
    assert out["agent_count"] == 4
    unknown = next(s for s in out["health"]["segments"] if s["key"] == "unknown")
    assert [m["agent_id"] for m in unknown["members"]] == ["new-pc"]


def test_overview_tolerates_malformed_list_entries_and_non_finite_numbers():
    """Every list field below (``encryption.volumes``, ``firewall.profiles``,
    ``disk.volumes``, ``win_update.recent``, ``reboot_pending.reasons``,
    ``defender_quarantine.items``) is an unvalidated agent-reported field
    (``Section`` allows extra fields with no shape check) -- a compromised or buggy
    agent putting a non-dict entry in a list, a non-list value where a list is
    expected, or a huge/non-finite number in a numeric field, previously crashed the
    whole-fleet Overview aggregation (AttributeError on `.get()` of a non-dict entry,
    OverflowError from `_num`/`float()`, TypeError from iterating/`len()`-ing a
    non-list ``reasons``/``items``), not just the offending host's own read.
    """

    # NB: recent_crashes/stability_index are deliberately not exercised for the
    # overflow/non-finite case here -- health_rules.evaluate_snapshot (invoked by
    # this test's own `_agent()` helper via `build_health`) scores reliability
    # from those fields on its own path, so `memory.percent_used` alone is enough
    # to prove this module's own `_num` (imported from `health_rules._number`).
    bogus = {
        "encryption": {"status": "warn", "summary": "", "volumes": ["not-a-dict"]},
        "firewall": {"status": "warn", "summary": "", "profiles": ["not-a-dict"]},
        "disk": {"status": "warn", "summary": "", "volumes": [123, {"mount": "C:", "percent_used": 50}]},
        "win_update": {"status": "warn", "summary": "", "recent": ["not-a-dict", {"kb": "KB1", "result": "failed"}]},
        "memory": {"status": "ok", "summary": "", "percent_used": int("9" * 320)},
        "reboot_pending": {"status": "warn", "summary": "", "pending": True, "reasons": 5},
        "defender_quarantine": {"status": "warn", "summary": "", "items": 5},
    }
    agents = [_agent("bogus-1", bogus, meta={"os": "windows"})]

    out = fleet_stats.aggregate_overview(agents, now=NOW)  # must not raise

    assert out["agent_count"] == 1
    # The one real dict entry in each malformed list still gets scored.
    posture = {m["key"]: m for m in out["posture"]["metrics"]}
    assert posture["encryption"]["unknown"] == 1  # no valid volume entry -> unknown, not compliant/noncompliant
    assert posture["firewall"]["unknown"] == 1
    top = {m["key"]: m for m in out["top"]["metrics"]}
    assert [e["value"] for e in top["disk"]["entries"]] == [50]
    kpis = {k["key"]: k for k in out["kpis"]}
    assert kpis["failed_updates"]["value"] == 1
    # A non-list reasons/items falls back to empty rather than crashing.
    assert kpis["quarantine"]["value"] == 0
    reboot_member = next(m for m in kpis["reboot"]["members"] if m["agent_id"] == "bogus-1")
    assert "unknown" in reboot_member["detail"]


def test_trend_buckets_by_day():
    points = {
        "a": [
            {"collected_at": "2026-06-05T08:00:00Z", "overall": "ok"},
            {"collected_at": "2026-06-05T20:00:00Z", "overall": "warn"},  # last of the day wins
            {"collected_at": "2026-06-06T09:00:00Z", "overall": "ok"},
        ],
        "b": [
            {"collected_at": "2026-06-05T10:00:00Z", "overall": "crit"},
            {"collected_at": "2026-06-06T10:00:00Z", "overall": "ok"},
        ],
    }
    days = fleet_stats.aggregate_trend(points, 30, now=NOW)["days"]
    by_date = {d["date"]: d for d in days}
    assert by_date["2026-06-05"]["warn"] == 1 and by_date["2026-06-05"]["crit"] == 1
    assert by_date["2026-06-06"]["ok"] == 2
    # drill-down members are present per status bucket
    assert [m["agent_id"] for m in by_date["2026-06-05"]["members"]["warn"]] == ["a"]


def test_trend_drops_points_outside_window():
    points = {"a": [
        {"collected_at": "2026-01-01T00:00:00Z", "overall": "ok"},  # well outside 30d
        {"collected_at": "2026-06-06T00:00:00Z", "overall": "ok"},
    ]}
    days = fleet_stats.aggregate_trend(points, 30, now=NOW)["days"]
    assert [d["date"] for d in days] == ["2026-06-06"]


def test_reliability_categories_aggregate():
    a1 = _agent("pc1", {"reliability": {
        "status": "warn", "summary": "", "recent_crashes": 50, "events": [
            {"source": "Application Error", "event_id": 1000, "level": "error", "count": 30,
             "category": "App crash / hang"},
            {"source": "disk", "event_id": 51, "level": "error", "count": 20,
             "category": "Disk & storage"}]}})
    a2 = _agent("pc2", {"reliability": {
        "status": "warn", "summary": "", "recent_crashes": 5, "events": [
            {"source": "Kernel-Power", "event_id": 41, "level": "critical", "count": 5,
             "category": "Power & boot"}]}})
    out = fleet_stats.aggregate_overview([a1, a2], now=NOW)["reliability_categories"]
    assert out["agents"] == ["pc1", "pc2"]
    assert set(out["categories"]) == {"App crash / hang", "Disk & storage", "Power & boot"}
    by = {(c["agent_id"], c["category"]): c for c in out["cells"]}
    assert by[("pc1", "App crash / hang")]["count"] == 30
    assert by[("pc2", "Power & boot")]["crit"] is True
    assert "Application Error ×30" in by[("pc1", "App crash / hang")]["detail"]
    # Each cell carries a member for drill-down.
    assert by[("pc1", "Disk & storage")]["members"][0]["agent_id"] == "pc1"


@pytest.mark.parametrize("events", [3.7, 5, True, "text", {"a": 1}])
def test_reliability_categories_ignores_events_that_are_not_a_list(events):
    """`reliability.events` is a section extra, so an agent can push any JSON
    value there; one such host must not take the fleet overview down for all."""

    odd = _agent("pc1", {"reliability": {"status": "ok", "summary": "", "events": events}})
    good = _agent("pc2", {"reliability": {"status": "warn", "summary": "", "events": [
        {"source": "disk", "event_id": 51, "level": "error", "count": 2,
         "category": "Disk & storage"}]}})
    out = fleet_stats.aggregate_overview([odd, good], now=NOW)["reliability_categories"]
    assert out["agents"] == ["pc2"]


def test_reliability_categories_flags_crit_on_serious_severity():
    # A group the LLM classified "serious" flags the heatmap cell
    # crit even though the agent-reported Windows level is plain "error", not
    # "critical" — content, not just the raw Windows level, drives the flag.
    a1 = _agent("pc1", {"reliability": {
        "status": "warn", "summary": "", "recent_crashes": 3, "events": [
            {"source": "Ntfs", "event_id": 55, "level": "error", "count": 3,
             "category": "Disk & storage", "severity": "serious"}]}})
    out = fleet_stats.aggregate_overview([a1], now=NOW)["reliability_categories"]
    cell = next(c for c in out["cells"] if c["category"] == "Disk & storage")
    assert cell["crit"] is True


def test_reliability_categories_suppressed_group_does_not_flag_crit():
    # A pattern the operator has suppressed (ADR-0041 / issue #166) must not
    # flag its heatmap cell crit -- but its raw count still colours the cell,
    # and is surfaced separately so a hot-but-not-crit cell is explained.
    a1 = _agent("pc1", {"reliability": {
        "status": "ok", "summary": "", "recent_crashes": 3439, "events": [
            {"source": "Microsoft-Windows-CAPI2", "event_id": 4176, "level": "error",
             "count": 3439, "category": "Windows service", "severity": "serious",
             "suppressed": True}]}})
    out = fleet_stats.aggregate_overview([a1], now=NOW)["reliability_categories"]
    cell = next(c for c in out["cells"] if c["category"] == "Windows service")
    assert cell["crit"] is False
    assert cell["count"] == 3439
    assert cell["suppressed"] == 3439


def test_reliability_categories_unsuppressed_serious_still_flags_crit():
    # Guard against over-filtering: an unsuppressed serious group still crits.
    a1 = _agent("pc1", {"reliability": {
        "status": "warn", "summary": "", "recent_crashes": 10, "events": [
            {"source": "disk", "event_id": 51, "level": "error", "count": 10,
             "category": "Disk & storage", "severity": "serious"}]}})
    out = fleet_stats.aggregate_overview([a1], now=NOW)["reliability_categories"]
    cell = next(c for c in out["cells"] if c["category"] == "Disk & storage")
    assert cell["crit"] is True
    assert cell["suppressed"] == 0


def test_reliability_categories_empty_without_events():
    # The baseline fleet's reliability sections carry only a count, no breakdown.
    out = fleet_stats.aggregate_overview(_fleet(), now=NOW)["reliability_categories"]
    assert out["cells"] == []


# -- route-level tests -----------------------------------------------------


def _bearer(app):
    return {"Authorization": f"Bearer {app.state.operator_token}"}


def test_fleet_overview_route(tmp_path):
    app = build_app(db_path=str(tmp_path / "overview.sqlite"))
    with TestClient(app) as c:
        store = app.state.store
        for a in _fleet():
            c.portal.call(partial(store.insert, a["agent_id"], "2026-06-07T00:00:00Z", a["snapshot"]))
        r = c.get("/api/fleet/overview", headers=_bearer(app))
        assert r.status_code == 200
        body = r.json()
        assert body["agent_count"] == 3
        assert {s["key"] for s in body["health"]["segments"]} == {"ok", "warn", "crit"}
        assert any(row["section"] == "disk" for row in body["sections"]["rows"])


def test_fleet_overview_requires_auth(tmp_path):
    app = build_app(db_path=str(tmp_path / "overview2.sqlite"))
    with TestClient(app) as c:
        assert c.get("/api/fleet/overview").status_code == 401
        assert c.get("/api/fleet/trend").status_code == 401


def test_fleet_trend_route(tmp_path):
    app = build_app(db_path=str(tmp_path / "trend.sqlite"))
    snap = {"disk": {"status": "warn", "summary": "C: 88% full", "volumes": [{"mount": "C:", "percent_used": 88}]}}
    # The route aggregates against the real wall-clock "now" (fleet_stats.aggregate_trend
    # has no way to inject one via HTTP), so the fixture snapshots must be anchored to
    # actual today rather than a hardcoded date, or this falls outside the 30-day window
    # and flakes out from under any date the suite happens to run on.
    today = datetime.now(timezone.utc).date()
    date_str = today.isoformat()
    with TestClient(app) as c:
        store = app.state.store
        c.portal.call(partial(store.insert, "laptop-1", f"{date_str}T09:00:00Z", snap))
        c.portal.call(partial(store.insert, "laptop-1", f"{date_str}T21:00:00Z", snap))
        r = c.get("/api/fleet/trend?days=30", headers=_bearer(app))
        assert r.status_code == 200
        days = r.json()["days"]
        assert len(days) == 1
        assert days[0]["date"] == date_str
        assert days[0]["warn"] == 1


def test_reliability_categories_route_fallback(tmp_path, monkeypatch):
    # With no API key the read path stamps every event group "Other" (graceful
    # degradation) but the heatmap still aggregates counts + drill-down detail.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = build_app(db_path=str(tmp_path / "relcat.sqlite"))
    snap = {"reliability": {"status": "warn", "summary": "", "recent_crashes": 40, "events": [
        {"source": "disk", "event_id": 51, "level": "error", "count": 40,
         "sample": "paging error", "last_seen": "2026-06-07T00:00:00Z"}]}}
    with TestClient(app) as c:
        store = app.state.store
        c.portal.call(partial(store.insert, "pc1", "2026-06-07T00:00:00Z", snap))
        r = c.get("/api/fleet/overview", headers=_bearer(app))
        assert r.status_code == 200
        rc = r.json()["reliability_categories"]
        assert rc["agents"] == ["pc1"]
        assert rc["categories"] == ["Other"]
        cell = rc["cells"][0]
        assert cell["count"] == 40
        assert "disk ×40" in cell["detail"]


def test_fleet_overview_does_not_block_on_slow_categorizer(tmp_path, monkeypatch):
    # A slow (or broken) Anthropic client used to block the whole request on
    # the classify call — an unbounded asyncio.to_thread await mid-response.
    # event_categories.categorize_events now caps that wait, so the route must
    # come back well within it regardless of how long the client actually
    # takes to answer.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    class _SlowMessages:
        def create(self, **_kwargs):
            time.sleep(2.0)  # comfortably above _CLASSIFY_WAIT_SECONDS (1.5s)
            raise RuntimeError("slow/broken API — never awaited by the route")

    class _SlowClient:
        messages = _SlowMessages()

    app = build_app(db_path=str(tmp_path / "slow_categorizer.sqlite"), client_factory=lambda: _SlowClient())
    snap = {"reliability": {"status": "warn", "summary": "", "recent_crashes": 40, "events": [
        {"source": "disk", "event_id": 51, "level": "error", "count": 40,
         "sample": "paging error", "last_seen": "2026-06-07T00:00:00Z"}]}}
    with TestClient(app) as c:
        store = app.state.store
        c.portal.call(partial(store.insert, "pc1", "2026-06-07T00:00:00Z", snap))
        t0 = time.monotonic()
        r = c.get("/api/fleet/overview", headers=_bearer(app))
        elapsed = time.monotonic() - t0
    assert r.status_code == 200
    assert elapsed < 3.0
    # Degrades exactly like the no-key path above: same fallback shape, counts
    # intact — the read never blocked long enough to get a real answer.
    rc = r.json()["reliability_categories"]
    assert rc["categories"] == ["Other"]
    assert rc["cells"][0]["count"] == 40


def test_overview_and_trend_share_one_daily_window(tmp_path, monkeypatch):
    # /api/fleet/overview and /api/fleet/trend?days=30 both walk the same
    # 30-day daily window per agent (the Overview tab fires both in parallel —
    # see index.html renderOverview). The route module's short-TTL memo around
    # store.daily_latest must serve the second call from the first's cached
    # rows instead of re-querying and re-decoding the same snapshots.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = build_app(db_path=str(tmp_path / "shared_window.sqlite"))
    today = datetime.now(timezone.utc).date().isoformat()
    snap = {"disk": {"status": "ok", "summary": "C: 40% full", "volumes": [{"mount": "C:", "percent_used": 40}]}}
    with TestClient(app) as c:
        store = app.state.store
        c.portal.call(partial(store.insert, "pc1", f"{today}T09:00:00Z", snap))

        calls = [0]
        real_daily_latest = store.daily_latest

        async def counting(agent_id, since, **kwargs):
            calls[0] += 1
            return await real_daily_latest(agent_id, since, **kwargs)

        store.daily_latest = counting

        r1 = c.get("/api/fleet/overview", headers=_bearer(app))
        r2 = c.get("/api/fleet/trend?days=30", headers=_bearer(app))
        assert r1.status_code == 200
        assert r2.status_code == 200
        # One agent, one shared (agent_id, since) window: the second route's
        # request must be served from the memo, not re-query the store.
        assert calls[0] == 1


def test_trend_window_not_served_from_a_different_window(tmp_path, monkeypatch):
    # The memo's cache key must include the window (`since`), or a days=7
    # request right after a days=30 one would wrongly reuse the wider window's
    # rows instead of re-querying for its own.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    app = build_app(db_path=str(tmp_path / "window_key.sqlite"))
    today = datetime.now(timezone.utc).date().isoformat()
    snap = {"disk": {"status": "ok", "summary": "C: 40% full", "volumes": [{"mount": "C:", "percent_used": 40}]}}
    with TestClient(app) as c:
        store = app.state.store
        c.portal.call(partial(store.insert, "pc1", f"{today}T09:00:00Z", snap))

        calls = [0]
        real_daily_latest = store.daily_latest

        async def counting(agent_id, since, **kwargs):
            calls[0] += 1
            return await real_daily_latest(agent_id, since, **kwargs)

        store.daily_latest = counting

        r1 = c.get("/api/fleet/trend?days=30", headers=_bearer(app))
        r2 = c.get("/api/fleet/trend?days=7", headers=_bearer(app))
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert calls[0] == 2


def test_echarts_asset_served_with_js_mime(tmp_path):
    """The vendored charting library is served from /assets with a JS mime type."""

    app = build_app(db_path=str(tmp_path / "echarts.sqlite"))
    with TestClient(app) as c:
        r = c.get("/assets/echarts.min.js")  # no auth: same public asset route as the logo
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/javascript")
        assert len(r.content) > 0


def test_fleet_overview_uses_persisted_classification_without_a_client(tmp_path, monkeypatch):
    # The heatmap category comes from the persisted verdict (ADR-0058) even
    # when no client can be built at all -- the read path finds a warm cache.
    from kenny_server import event_categories

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def _no_client():
        raise AssertionError("no client must be constructed")

    app = build_app(db_path=str(tmp_path / "persisted.sqlite"), client_factory=_no_client)
    snap = {"reliability": {"status": "ok", "summary": "", "recent_crashes": 40, "events": [
        {"source": "disk", "event_id": 51, "level": "error", "count": 40,
         "sample": "paging error", "last_seen": "2026-06-07T00:00:00Z"}]}}
    event_categories.reset_state()
    try:
        with TestClient(app) as c:
            c.portal.call(partial(app.state.classification_store.upsert_many, [{
                "source": "disk", "event_id": 51, "category": "Disk & storage",
                "severity": "serious", "cause": "bad sectors", "model": event_categories.verdict_model_tag(),
            }]))
            c.portal.call(event_categories.load_persisted)
            c.portal.call(partial(app.state.store.insert, "pc1", "2026-06-07T00:00:00Z", snap))
            rc = c.get("/api/fleet/overview", headers=_bearer(app)).json()["reliability_categories"]
            assert rc["categories"] == ["Disk & storage"]
            assert rc["cells"][0]["count"] == 40
    finally:
        event_categories.reset_state()


def test_health_mix_and_section_severity_ignore_posture():
    # A posture-only host is an ok host in the donut and contributes no row
    # to the per-section severity bars (ADR-0058).
    a = _agent("posture-pc", {
        "encryption": {"status": "ok", "summary": "", "volumes": [{"mount": "C:", "protection_status": 0}]},
        "disk": {"status": "ok", "summary": "", "volumes": [{"mount": "C:", "percent_used": 10}]},
    })
    assert a["health"]["overall"] == "ok"
    out = fleet_stats.aggregate_overview([a], now=NOW)
    assert [(s["key"], s["value"]) for s in out["health"]["segments"]] == [("ok", 1)]
    assert out["sections"]["rows"] == []
