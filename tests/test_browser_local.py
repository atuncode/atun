"""A dev server on localhost can be opened (that is what 'check my app in the browser' means); nothing else on the machine or LAN can,
and a public page can never reach into localhost."""
from atun.tools.web import check_url, is_local_host


def test_localhost_is_refused_by_default_but_allowed_for_a_page_you_open():
    assert "not a public address" in (check_url("http://localhost:3000") or "")
    assert check_url("http://localhost:3000", local=True) is None
    assert check_url("http://127.0.0.1:8080/x", local=True) is None


def test_the_lan_and_cloud_metadata_stay_blocked_even_for_local_opens():
    for u in ("http://192.168.1.10/", "http://10.0.0.5:3000", "http://169.254.169.254/latest/meta-data/"):
        assert "not a public address" in (check_url(u, local=True) or ""), u


def test_it_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("ATUN_BROWSER_LOCAL", "0")
    assert not is_local_host("http://localhost:3000")
    assert check_url("http://localhost:3000", local=True)


def test_a_local_page_may_download_its_own_files_but_a_public_page_may_not_reach_localhost():
    from atun.tools.chrome import BrowserSession
    b = BrowserSession.__new__(BrowserSession)
    b.local = False
    from atun.tools.web import check_url as real
    assert real("http://localhost:3000/a.png")                       # not from a public page
    assert real("http://localhost:3000/a.png", local=True) is None   # from a page you opened on this machine
