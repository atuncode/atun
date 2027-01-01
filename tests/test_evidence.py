"""Evidence store + finding normalizer (atun/security/evidence.py): every scanner's output shape maps onto one Finding record, the full
raw output is kept on disk instead of being cut at MAX_TOOL_CHARS, and a re-scan can be diffed against an earlier one."""
import json

from atun.security import evidence
from atun.security.evidence import Finding, diff, normalize, severity_of, sort_findings, summary


def test_severity_words_and_cvss_scores_fold_onto_the_five_levels():
    assert severity_of("CRITICAL") == "critical" and severity_of("moderate") == "medium"
    assert severity_of("warning") == "medium" and severity_of("informational") == "info"
    assert severity_of(9.8) == "critical" and severity_of(7.1) == "high" and severity_of(4.0) == "medium"
    assert severity_of(None) == "info" and severity_of("something-new") == "info"      # never silently 'high'


def test_nuclei_jsonl_becomes_one_finding_per_line():
    out = "\n".join(json.dumps(x) for x in [
        {"template-id": "CVE-2021-44228", "info": {"name": "Log4j RCE", "severity": "critical"},
         "host": "https://a.example.com", "matched-at": "https://a.example.com/login", "matcher-name": "rce"},
        {"template-id": "tech-detect", "info": {"name": "Nginx", "severity": "info"}, "host": "https://a.example.com"},
    ])
    fs = normalize("nuclei", out, "https://a.example.com")
    assert len(fs) == 2
    top = sort_findings(fs)[0]
    assert top.severity == "critical" and top.title == "Log4j RCE" and top.location.endswith("/login")
    assert top.id.startswith("nuclei-") and top.tool == "nuclei"


def test_semgrep_json_maps_severity_and_location():
    out = json.dumps({"results": [{"check_id": "python.lang.security.audit.eval", "path": "app.py", "start": {"line": 12},
                                   "extra": {"message": "eval() is dangerous", "severity": "ERROR",
                                             "metadata": {"references": ["https://example.com/rule"]}}}]})
    fs = normalize("semgrep", out, ".")
    assert len(fs) == 1 and fs[0].severity == "high" and fs[0].location == "app.py:12"
    assert "eval()" in fs[0].title and fs[0].reference == "https://example.com/rule"


def test_bandit_json_maps_severity_and_line():
    out = json.dumps({"results": [{"test_id": "B307", "test_name": "blacklist", "issue_severity": "MEDIUM",
                                   "issue_text": "Use of eval", "filename": "app.py", "line_number": 7}]})
    fs = normalize("bandit", out, ".")
    assert len(fs) == 1 and fs[0].severity == "medium" and fs[0].location == "app.py:7" and "B307" in fs[0].title


def test_gitleaks_and_trivy_and_osv_json_are_parsed():
    gl = json.dumps([{"RuleID": "aws-access-key", "Description": "AWS key", "File": "conf.py", "StartLine": 3,
                      "Secret": "AKIAIOSFODNN7EXAMPLE", "Match": "AKIAIOSFODNN7EXAMPLE"}])
    fs = normalize("gitleaks", gl, ".")
    assert fs and fs[0].severity == "high" and fs[0].location == "conf.py:3"
    assert "AKIAIOSFODNN7EXAMPLE" not in fs[0].evidence          # the secret itself is not copied into the report

    tr = json.dumps({"Results": [{"Target": "requirements.txt", "Vulnerabilities": [
        {"VulnerabilityID": "CVE-2023-1", "Title": "bad lib", "Severity": "HIGH", "PkgName": "lib", "InstalledVersion": "1.0"}]}]})
    fs = normalize("trivy", tr, ".")
    assert fs and fs[0].severity == "high" and "CVE-2023-1" in fs[0].title and "lib" in fs[0].location

    osv = json.dumps({"results": [{"source": {"path": "go.mod"}, "packages": [{"package": {"name": "x"},
            "vulnerabilities": [{"id": "GHSA-1", "summary": "bad", "database_specific": {"severity": "MODERATE"}}]}]}]})
    fs = normalize("osv-scanner", osv, ".")
    assert fs and fs[0].severity == "medium" and "GHSA-1" in fs[0].title


def test_nmap_text_keeps_open_ports_as_low_findings():
    out = ("Starting Nmap 7.94\nNmap scan report for 10.0.0.5\n"
           "22/tcp   open  ssh     OpenSSH 8.9\n443/tcp  open  https   nginx 1.24\n"
           "Nmap done: 1 IP address (1 host up) scanned in 3.2 seconds\n")
    fs = normalize("nmap", out, "10.0.0.5")
    assert len(fs) == 2 and all(f.severity == "low" for f in fs)
    assert any("22/tcp" in f.title and "ssh" in f.title for f in fs)


def test_unknown_tool_output_is_kept_as_one_info_finding_not_dropped():
    fs = normalize("whatweb", "https://a.example.com [200 OK] nginx", "https://a.example.com")
    assert len(fs) == 1 and fs[0].severity == "info" and fs[0].tool == "whatweb"


def test_finding_ids_are_stable_across_runs_and_diff_reports_new_fixed_changed():
    a = [Finding(id="x-1", tool="nuclei", severity="high", title="t", location="a"),
         Finding(id="x-2", tool="nuclei", severity="low", title="u", location="b")]
    b = [Finding(id="x-1", tool="nuclei", severity="critical", title="t", location="a"),
         Finding(id="x-3", tool="nuclei", severity="medium", title="v", location="c")]
    d = diff(a, b)
    assert [f.id for f in d["new"]] == ["x-3"] and [f.id for f in d["fixed"]] == ["x-2"]
    assert [(o.id, n.severity) for o, n in d["changed"]] == [("x-1", "critical")]


def test_summary_counts_by_severity():
    fs = [Finding(id="1", tool="t", severity="high", title="a"), Finding(id="2", tool="t", severity="high", title="b"),
          Finding(id="3", tool="t", severity="info", title="c")]
    assert summary(fs) == "2 high, 1 info" and summary([]) == "no findings"


def test_save_writes_the_full_output_and_load_reads_it_back(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "proj"
    root.mkdir()
    big = "x" * 50_000
    p = evidence.save(root, "nmap", ["nmap", "-sV", "10.0.0.5"], "10.0.0.5", 0, big, [])
    assert p is not None and p.exists() and p.parent == evidence.evidence_dir(root)
    rec = evidence.load(p)
    assert rec["output"] == big and rec["argv"][0] == "nmap" and rec["exit"] == 0
    assert evidence.latest(root, "nmap") == [p] and evidence.latest(root, "nikto") == []


def test_two_projects_do_not_share_an_engagement(tmp_path):
    a, b = tmp_path / "one", tmp_path / "two"
    a.mkdir()
    b.mkdir()
    assert evidence.engagement_of(a) != evidence.engagement_of(b)
    assert evidence.engagement_of(a).startswith("one-")


def test_save_never_raises_when_the_state_dir_is_unwritable(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STATE_DIR", "/proc/definitely-not-writable")
    root = tmp_path / "proj"
    root.mkdir()
    assert evidence.save(root, "nmap", ["nmap"], "10.0.0.5", 0, "out", []) is None


def test_osv_severity_is_not_downgraded_by_an_unparsed_cvss_vector():
    from atun.security import evidence
    assert evidence.score_severity("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") is None
    assert evidence.score_severity("not a score") is None
    assert evidence.score_severity(9.1) == "critical"
    assert evidence.score_severity("7.5") == "high"
    doc = {"results": [{"packages": [{"package": {"name": "pkg"}, "vulnerabilities": [
        {"id": "OSV-1", "database_specific": {"severity": "CRITICAL"}, "severity": [{"score": "CVSS:3.1/garbled"}]}]}]}]}
    found = evidence._osv(__import__("json").dumps(doc), "t")
    assert found[0].severity == "critical"
