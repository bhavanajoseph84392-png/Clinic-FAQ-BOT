import app.main as main


def test_weekly_button_route_is_registered_and_posts():
    paths = {(r.path, tuple(sorted(r.methods or []))) for r in main.app.routes if hasattr(r, "methods")}
    assert ("/admin/analytics/send-weekly", ("POST",)) in paths


def test_analytics_template_has_send_weekly_form():
    html = open("app/templates/analytics.html", encoding="utf-8").read()
    assert 'action="/admin/analytics/send-weekly"' in html
    assert "Send weekly summary now" in html


def test_send_weekly_route_calls_summary_for_own_clinic(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "send_weekly_summary", lambda cid: calls.append(cid) or True)
    import asyncio
    resp = asyncio.run(main.send_weekly_now({"clinic_id": "clinic-1"}))
    assert calls == ["clinic-1"]
    assert resp.headers["location"] == "/admin/analytics?weekly=sent"
