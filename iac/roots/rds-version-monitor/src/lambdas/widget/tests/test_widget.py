"""
Date: August 29, 2026
Summary: Tests for the widget Lambda: parameter validation,
    HTML escaping of untrusted values, and describe short-circuit.
Inputs: None.
Outputs: pytest test results.
"""

import pytest
from hypothesis import given
from hypothesis import strategies as st

import index


def test_describe_shortcircuit():
    assert "compliance" in index.handler({"describe": True}, None).lower()


def test_validate_defaults():
    p = index.validate_params({})
    assert p["limit"] == index.DEFAULT_PAGE_SIZE == 100
    assert p["page"] == 1 and p["engine"] == "" and p["sort"] == "default"


def test_stored_widget_params_are_ignored():
    # The dashboard sets no widget params; anything stored there has no effect.
    stored = {"engine": "x" * 41, "isEol": "maybe", "limit": 5, "page": 3,
              "reset": True, "filters": {"f_account": "111"}}
    assert index.validate_params({"widgetContext": {"params": stored}}) == index.validate_params({})


def test_render_escapes_html():
    records = [{"AccountId": "1", "ResourceName": "<script>alert(1)</script>",
                "ResourceId": "arn:...:db:x",
                "Engine": "postgres", "EngineVersion": "16.11",
                "LatestMinorUpgrade": "16.15", "LatestMajorUpgrade": "18.6", "IsEOL": "false",
                "Region": "us-east-1", "LastChecked": "2026-08-29"}]
    out = index.render_html(records)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_render_shows_friendly_name_not_arn():
    records = [{"AccountId": "1", "ResourceName": "database-1",
                "ResourceId": "arn:aws:rds:us-east-1:1:db:database-1",
                "Engine": "postgres", "EngineVersion": "16.11",
                "LatestMinorUpgrade": "16.15", "LatestMajorUpgrade": "18.6",
                "IsEOL": "false", "Region": "us-east-1", "LastChecked": "2026-08-29"}]
    out = index.render_html(records)
    assert "<td>database-1</td>" in out       # friendly name shown
    assert "arn:aws:rds" not in out            # not the raw ARN


def test_render_has_upgrade_columns():
    """Header shows 'Latest Minor Upgrade' and 'Latest Major Upgrade', sourced
       from the ValidUpgradeTarget-derived fields."""
    records = [{"AccountId": "1", "ResourceId": "db1", "Engine": "postgres",
                "EngineVersion": "16.11",
                "LatestMinorUpgrade": "16.15", "LatestMajorUpgrade": "18.6",
                "IsEOL": "false", "Region": "us-east-1", "LastChecked": "2026-08-29"}]
    out = index.render_html(records)
    assert "<th>Latest Minor Upgrade</th>" in out
    assert "<th>Latest Major Upgrade</th>" in out
    assert "<th>Recommended</th>" not in out
    assert "<th>Latest GA Version</th>" not in out
    assert "<td>16.15</td>" in out  # latest minor upgrade
    assert "<td>18.6</td>" in out   # latest major upgrade


def test_empty_table_colspan_matches_columns():
    out = index.render_html([])
    assert "colspan='16'" in out


def test_render_cluster_and_both_auto_minor_upgrade_columns():
    """The table shows the parent Cluster plus instance-level and cluster-level
       auto minor upgrade, so a member diverging from its cluster is visible."""
    records = [
        {"AccountId": "1", "ResourceId": "arn:r", "ResourceName": "sv2-reader",
         "ClusterId": "sv2", "Engine": "aurora-postgresql", "EngineVersion": "17.9",
         "IsEOL": "false",
         "InstanceAutoMinorVersionUpgrade": "false",
         "ClusterAutoMinorVersionUpgrade": "true",
         "Region": "us-east-1", "LastChecked": "2026-08-29"},
    ]
    out = index.render_html(records)
    assert "<th>Cluster</th>" in out
    assert "<th>Instance Auto Minor Upgrade</th>" in out
    assert "<th>Cluster Auto Minor Upgrade</th>" in out
    # Instance (false) then cluster (true), adjacent, in that order.
    assert "<td>false</td><td>true</td>" in out
    assert "<td>sv2</td>" in out


def test_render_extended_support_column():
    """The 'Extended Support Ends' column shows the end date only when the DB is
       currently on extended support; blank otherwise."""
    records = [
        {"AccountId": "1", "ResourceName": "pg11", "ResourceId": "arn:...:cluster:pg11",
         "Engine": "aurora-postgresql", "EngineVersion": "11.9",
         "LatestMinorUpgrade": "11.21", "LatestMajorUpgrade": "18.4", "IsEOL": "false",
         "StandardSupportEndDate": "2024-02-29", "ExtendedSupportEndDate": "2027-03-31",
         "OnExtendedSupport": "true",
         "Region": "us-east-1", "LastChecked": "2026-08-29"},
        {"AccountId": "1", "ResourceName": "pg17", "ResourceId": "arn:...:cluster:pg17",
         "Engine": "aurora-postgresql", "EngineVersion": "17.4",
         "LatestMinorUpgrade": "17.10", "LatestMajorUpgrade": "18.4", "IsEOL": "false",
         "StandardSupportEndDate": "2030-02-28", "ExtendedSupportEndDate": "2033-02-28",
         "OnExtendedSupport": "false",
         "Region": "us-east-1", "LastChecked": "2026-08-29"},
    ]
    out = index.render_html(records)
    assert "<th>Extended Support Ends</th>" in out
    # On-extended-support DB shows its deadline.
    assert "<td>2027-03-31</td>" in out
    # Not-on-extended DB must NOT surface its (future) extended date.
    assert "2033-02-28" not in out


@given(st.integers(min_value=-10**9, max_value=10**9))
def test_page_always_in_bounds(page):
    """The validated page number always lands within [1, MAX_PAGE_NUMBER]."""
    p = index.validate_params({"page": page})
    assert 1 <= p["page"] <= index.MAX_PAGE_NUMBER


# --- Filter bar -----------------------------------------------------------

def _rows():
    return [
        {"AccountId": "111", "ResourceName": "a-writer", "ResourceId": "arn:a1",
         "ClusterId": "a", "Engine": "aurora-postgresql", "EngineVersion": "13.9",
         "Region": "us-east-1", "IsEOL": "false", "IsOutdatedMinor": "true",
         "IsMajorOutdated": "true", "OnExtendedSupport": "true",
         "ExtendedSupportEndDate": "2029-02-28",
         "InstanceAutoMinorVersionUpgrade": "false", "ClusterAutoMinorVersionUpgrade": "true"},
        {"AccountId": "111", "ResourceName": "b-writer", "ResourceId": "arn:b1",
         "ClusterId": "b", "Engine": "aurora-postgresql", "EngineVersion": "17.9",
         "Region": "us-west-2", "IsEOL": "false", "IsOutdatedMinor": "false",
         "IsMajorOutdated": "false", "OnExtendedSupport": "false",
         "InstanceAutoMinorVersionUpgrade": "true", "ClusterAutoMinorVersionUpgrade": "true"},
        {"AccountId": "222", "ResourceName": "plain", "ResourceId": "arn:p",
         "ClusterId": "", "Engine": "mysql", "EngineVersion": "5.7.44",
         "Region": "us-east-1", "IsEOL": "true", "IsOutdatedMinor": "false",
         "IsMajorOutdated": "true", "OnExtendedSupport": "false",
         "InstanceAutoMinorVersionUpgrade": "true", "ClusterAutoMinorVersionUpgrade": ""},
    ]


def _forms(**values):
    return {"widgetContext": {"forms": {"all": values}}}


def _names(records):
    return [r["ResourceName"] for r in records]


def test_filters_by_account_engine_region_cluster():
    rows = _rows()
    f = index.validate_params(_forms(f_account="111"))
    assert _names(index.apply_filters(rows, f)) == ["a-writer", "b-writer"]
    f = index.validate_params(_forms(f_engine="mysql"))
    assert _names(index.apply_filters(rows, f)) == ["plain"]
    f = index.validate_params(_forms(f_region="us-west-2"))
    assert _names(index.apply_filters(rows, f)) == ["b-writer"]
    f = index.validate_params(_forms(f_cluster="a"))
    assert _names(index.apply_filters(rows, f)) == ["a-writer"]


def test_filters_by_status():
    rows = _rows()
    expect = {
        "eol": ["plain"],
        "extended": ["a-writer"],
        "major": ["a-writer", "plain"],
        "minor": ["a-writer"],
        # On the latest minor: b-writer, and plain (EOL but on its latest minor).
        "minor_ok": ["b-writer", "plain"],
        # No newer major available.
        "major_ok": ["b-writer"],
        # Not EOL, and current on both minor and major.
        "uptodate": ["b-writer"],
    }
    for status, names in expect.items():
        f = index.validate_params(_forms(f_status=status))
        assert _names(index.apply_filters(rows, f)) == names, status


def test_single_auto_upgrade_filter_options():
    """One Auto-upgrade dropdown covers instance on/off, cluster on/off, both on
       and mismatch. A blank setting (cluster on a standalone instance) never
       matches an on/off option for that setting."""
    rows = _rows()

    def run(value):
        return _names(index.apply_filters(rows, index.validate_params(_forms(f_amvu=value))))

    assert run("inst_on") == ["b-writer", "plain"]
    assert run("inst_off") == ["a-writer"]
    assert run("clus_on") == ["a-writer", "b-writer"]
    assert run("clus_off") == []
    assert run("both_on") == ["b-writer"]
    assert run("mismatch") == ["a-writer"]
    assert run("") == ["a-writer", "b-writer", "plain"]


def test_rejects_bad_auto_upgrade_value():
    with pytest.raises(ValueError):
        index.validate_params(_forms(f_amvu="true"))


def test_auto_upgrade_dropdown_renders_once_and_carries_through_paging():
    rows = _rows() * 60
    f = index.validate_params(_forms(f_amvu="clus_on"))
    out = index.render_page(rows, f, "arn:w")
    assert out.count('name="f_amvu"') == 1
    assert "Mismatch (instance ≠ cluster)" in out
    assert "Instance auto-upgrade" not in out and "Auto-upgrade mismatch" not in out
    assert '"f_amvu": "clus_on"' in out  # carried on Next
    assert index._applied_filters(f)["f_amvu"] == "clus_on"


def test_status_dropdown_lists_up_to_date_options():
    out = index.render_page(_rows(), index.validate_params({}), "arn:w")
    for label in ("Up to date minor version", "Up to date major version",
                  "Completely up to date"):
        assert f">{label}</option>" in out


def test_sort_is_first_control_and_styled_distinctly():
    out = index.render_page(_rows(), index.validate_params({}), "arn:w")
    first_select = out.index("<select ")
    assert out.index('name="f_sort"') == first_select + len("<select ")
    assert '<label class="fb-sort">Sort' in out
    assert "label.fb-sort" in out  # accent style present


def test_filters_combine():
    f = index.validate_params(_forms(f_account="111", f_status="uptodate"))
    assert _names(index.apply_filters(_rows(), f)) == ["b-writer"]


def test_sort_by_extended_support_end_puts_extended_rows_first():
    rows = _rows()
    assert _names(index.sort_records(rows, "extended"))[0] == "a-writer"
    assert _names(index.sort_records(rows, "engine")) == ["a-writer", "b-writer", "plain"]


def test_validate_rejects_unknown_status_sort_and_mismatch():
    for bad in (_forms(f_status="nope"), _forms(f_sort="nope"),
                _forms(f_amvu="maybe"), _forms(f_account="x" * 300),
                _forms(f_engine=["list"])):
        with pytest.raises(ValueError):
            index.validate_params(bad)


def test_reset_ignores_submitted_filters():
    event = _forms(f_account="111", f_status="eol")
    event["reset"] = True
    f = index.validate_params(event)
    assert f["account"] == "" and f["status"] == ""


def test_render_page_keeps_selection_counts_and_escapes_options():
    rows = _rows() + [{"AccountId": "<b>x</b>", "ResourceName": "evil", "ResourceId": "arn:e"}]
    f = index.validate_params(_forms(f_account="111"))
    out = index.render_page(rows, f, "arn:aws:lambda:us-east-1:1:function:w")
    # Selection preserved and counts reported.
    assert '<option value="111" selected>111</option>' in out
    assert "Page 1 of 1 · 2 matching (4 total)" in out
    # Option values from the data are escaped.
    assert "<b>x</b>" not in out and "&lt;b&gt;x&lt;/b&gt;" in out
    # Apply and Clear re-invoke this function, plus one Plan button for the
    # matching row that needs an upgrade (a-writer); b-writer is up to date.
    assert out.count('action="call" endpoint="arn:aws:lambda:us-east-1:1:function:w"') == 3
    assert out.count(">Plan</a>") == 1


def _many(n):
    return [{"AccountId": "1", "ResourceName": f"db{i:03d}", "ResourceId": f"arn:{i}"}
            for i in range(n)]


def test_pagination_first_page_has_next_only():
    out = index.render_page(_many(250), index.validate_params({}), "arn:w")
    assert "Page 1 of 3 · 250 matching (250 total)" in out
    assert "<td>db000</td>" in out and "<td>db099</td>" in out
    assert "<td>db100</td>" not in out
    assert ">Next</a>" in out and ">Prev</a>" not in out


def test_pagination_middle_and_last_pages():
    mid = index.render_page(_many(250), index.validate_params({"page": 2}), "arn:w")
    assert "Page 2 of 3" in mid and "<td>db100</td>" in mid and "<td>db199</td>" in mid
    assert ">Prev</a>" in mid and ">Next</a>" in mid
    last = index.render_page(_many(250), index.validate_params({"page": 3}), "arn:w")
    assert "<td>db249</td>" in last and ">Next</a>" not in last


def test_page_past_end_clamps_to_last_page():
    out = index.render_page(_many(250), index.validate_params({"page": 99}), "arn:w")
    assert "Page 3 of 3" in out and "<td>db249</td>" in out


def test_bad_page_falls_back_to_first_page():
    for bad in ("abc", None, -5, 0):
        assert index.validate_params({"page": bad})["page"] == 1


def test_prev_next_carry_filters_and_page_keeps_them():
    """Prev/Next embed the applied filters; invoking with only those carried
       filters (no form submission) keeps the filtering."""
    rows = _rows() * 60  # 180 rows, 120 of them in account 111
    f = index.validate_params(_forms(f_account="111"))
    out = index.render_page(rows, f, "arn:w")
    assert "Page 1 of 2 · 120 matching" in out
    assert '&quot;' not in out.split(">Next</a>")[1].split("</cwdb-action>")[0]
    assert '"f_account": "111"' in out
    # Simulate the Next click: page 2 + carried filters, no forms.
    carried = index._applied_filters(f)
    f2 = index.validate_params({"page": 2, "filters": carried})
    assert f2["account"] == "111" and f2["page"] == 2
    assert "Page 2 of 2 · 120 matching" in index.render_page(rows, f2, "arn:w")


def test_rows_all_shows_every_match_without_paging():
    f = index.validate_params(_forms(f_rows="all"))
    out = index.render_page(_many(250), f, "arn:w")
    assert "Showing all · 250 matching (250 total)" in out
    assert "<td>db000</td>" in out and "<td>db249</td>" in out
    assert ">Next</a>" not in out and ">Prev</a>" not in out
    assert '<option value="all" selected>All</option>' in out


def test_rows_page_size_option_changes_page_size():
    f = index.validate_params(_forms(f_rows="25"))
    out = index.render_page(_many(60), f, "arn:w")
    assert "Page 1 of 3 · 60 matching" in out
    assert "<td>db024</td>" in out and "<td>db025</td>" not in out


def test_rows_all_is_capped_with_a_note(monkeypatch):
    monkeypatch.setattr(index, "MAX_ALL_ROWS", 10)
    out = index.render_page(_many(30), index.validate_params(_forms(f_rows="all")), "arn:w")
    assert "Showing the first 10 of 30 matching" in out
    assert "<td>db009</td>" in out and "<td>db010</td>" not in out


def test_rows_choice_carries_through_paging_and_rejects_bad_values():
    f = index.validate_params(_forms(f_rows="50", f_account="1"))
    assert index._applied_filters(f)["f_rows"] == "50"
    f2 = index.validate_params({"page": 2, "filters": index._applied_filters(f)})
    assert f2["limit"] == 50 and f2["account"] == "1"
    with pytest.raises(ValueError):
        index.validate_params(_forms(f_rows="1000"))


def test_reset_goes_to_page_one():
    assert index.validate_params({"page": 5, "reset": True})["page"] == 1


def test_rejects_non_object_filters():
    with pytest.raises(ValueError):
        index.validate_params({"filters": "f_account=111"})


# --- Planned upgrades -----------------------------------------------------

from datetime import date  # noqa: E402

from common import plans as plans_lib  # noqa: E402

TODAY = date(2026, 9, 1)
ACCT = "111111111111"


def _cluster_rows():
    """Two members of one Aurora cluster on extended support, plus a standalone
       up-to-date instance."""
    base = {"AccountId": ACCT, "Engine": "aurora-postgresql", "EngineVersion": "13.9",
            "Region": "us-east-1", "ClusterId": "pg13", "IsEOL": "false",
            "IsOutdatedMinor": "true", "IsMajorOutdated": "true",
            "OnExtendedSupport": "true", "ExtendedSupportEndDate": "2029-02-28",
            "StandardSupportEndDate": "2026-02-28",
            "LatestMinorUpgrade": "13.23", "LatestMajorUpgrade": "18.6"}
    w = dict(base, ResourceName="pg13-writer",
             ResourceId=f"arn:aws:rds:us-east-1:{ACCT}:db:pg13-writer")
    r = dict(base, ResourceName="pg13-reader",
             ResourceId=f"arn:aws:rds:us-east-1:{ACCT}:db:pg13-reader")
    ok = {"AccountId": ACCT, "ResourceName": "ok", "ClusterId": "",
          "ResourceId": f"arn:aws:rds:us-east-1:{ACCT}:db:ok", "Engine": "mysql",
          "IsEOL": "false", "IsOutdatedMinor": "false", "IsMajorOutdated": "false"}
    return [w, r, ok]


CLUSTER_KEY = f"arn:aws:rds:us-east-1:{ACCT}:cluster:pg13"


def test_plan_key_is_shared_by_cluster_members():
    w, r, ok = _cluster_rows()
    assert plans_lib.plan_key(w) == plans_lib.plan_key(r) == CLUSTER_KEY
    assert plans_lib.plan_key(ok) == ok["ResourceId"]


def test_plan_deadline_and_date_validation():
    rows = _cluster_rows()[:2]
    deadline, reason = plans_lib.plan_deadline(rows, TODAY)
    assert deadline == date(2029, 2, 28) and "Extended Support ends" in reason
    ok, err = plans_lib.validate_plan_date("2027-01-15", rows, TODAY)
    assert ok == date(2027, 1, 15) and err == ""
    for bad, expect in (("2026-08-31", "past"), ("2029-03-01", "2029-02-28"),
                        ("15/01/2027", "YYYY-MM-DD"), ("", "YYYY-MM-DD")):
        d, err = plans_lib.validate_plan_date(bad, rows, TODAY)
        assert d is None and expect in err


def test_plan_deadline_uses_standard_support_end_when_not_yet_extended():
    row = {"OnExtendedSupport": "false", "StandardSupportEndDate": "2027-02-28"}
    d, reason = plans_lib.plan_deadline([row], TODAY)
    assert d == date(2027, 2, 28) and "Extended Support charges start" in reason


def test_plan_state_planned_overdue_and_done():
    w = _cluster_rows()[0]
    assert plans_lib.plan_state(w, {"PlannedUpgradeDate": "2026-12-01"}, TODAY) == "planned"
    assert plans_lib.plan_state(w, {"PlannedUpgradeDate": "2026-08-01"}, TODAY) == "overdue"
    upgraded = dict(w, IsOutdatedMinor="false", IsMajorOutdated="false")
    assert plans_lib.plan_state(upgraded, {"PlannedUpgradeDate": "2026-08-01"}, TODAY) == ""


def test_plan_state_is_done_once_the_target_version_is_reached():
    w = _cluster_rows()[0]  # aurora-postgresql 13.9, still flagged outdated
    plan = {"PlannedUpgradeDate": "2026-12-01", "TargetVersion": "13.23"}
    assert plans_lib.plan_state(w, plan, TODAY) == "planned"
    for version in ("13.23", "13.24", "18.6"):
        assert plans_lib.plan_state(dict(w, EngineVersion=version), plan, TODAY) == ""
    # No target, or one that can't be parsed: the date decides, as before.
    assert plans_lib.plan_state(dict(w, EngineVersion="13.23"),
                                {"PlannedUpgradeDate": "2026-12-01"}, TODAY) == "planned"
    assert plans_lib.plan_state(w, dict(plan, TargetVersion="garbage"), TODAY) == "planned"


def test_plan_state_ignores_a_plan_set_on_an_earlier_database_with_the_same_name():
    w = dict(_cluster_rows()[0], PlanResourceUid="cluster-NEW")
    old = {"PlannedUpgradeDate": "2026-12-01", "PlanResourceUid": "cluster-OLD"}
    assert plans_lib.plan_state(w, old, TODAY) == ""
    assert plans_lib.plan_state(w, dict(old, PlanResourceUid="cluster-NEW"), TODAY) == "planned"
    # Saved before resource IDs were recorded, or a row scanned before then: applies.
    assert plans_lib.plan_state(w, {"PlannedUpgradeDate": "2026-12-01"}, TODAY) == "planned"
    assert plans_lib.plan_state(_cluster_rows()[0], old, TODAY) == "planned"


def _plan_event(action=None, forms=None, **extra):
    ctx = {"forms": {"all": forms}} if forms is not None else {}
    event = {"widgetContext": ctx, **extra}
    if action:
        event[action] = {"account": ACCT, "key": CLUSTER_KEY}
    return event


def test_plan_actions_in_widget_params_are_ignored():
    for action in ("edit", "save", "clear_plan"):
        event = {"widgetContext": {"params": {action: {"account": ACCT, "key": CLUSTER_KEY}}}}
        assert index.parse_plan_action(event) is None
    assert index.parse_plan_action(_plan_event("clear_plan")) == ("clear_plan", ACCT, CLUSTER_KEY)


def test_edit_shows_plan_form_with_deadline_and_targets():
    out = index.handle(_plan_event("edit"), "arn:w", _cluster_rows(), {}, TODAY)
    assert "Plan upgrade for cluster pg13 (2 instances)" in out
    assert 'type="date" name="p_date"' in out and 'max="2029-02-28"' in out
    assert '<option value="13.23">13.23</option>' in out
    assert '<option value="18.6">18.6</option>' in out
    assert ">Save plan</a>" in out and ">Remove plan</a>" not in out


def test_save_writes_one_plan_for_the_cluster_and_shows_it_on_both_rows():
    saved = {}

    def fake_save(account, key, plan):
        saved.update(account=account, key=key, **plan)

    def reload():
        return {(ACCT, CLUSTER_KEY): {"PlannedUpgradeDate": saved["date"],
                                      "TargetVersion": saved["target"]}}

    event = _plan_event("save", {"p_date": "2027-01-15", "p_target": "13.23", "p_ticket": "CHG-1"})
    out = index.handle(event, "arn:w", _cluster_rows(), {}, TODAY, save=fake_save, reload=reload)
    assert saved == {"account": ACCT, "key": CLUSTER_KEY, "date": "2027-01-15",
                     "target": "13.23", "ticket": "CHG-1", "resource_uid": ""}
    assert "Planned upgrade saved for 2027-01-15." in out
    assert out.count("<td>2027-01-15 → 13.23</td>") == 2  # writer and reader
    assert out.count(">Edit plan</a>") == 2


def test_save_rejects_date_past_deadline_and_keeps_form_open():
    called = []
    event = _plan_event("save", {"p_date": "2030-01-01", "p_target": "", "p_ticket": ""})
    out = index.handle(event, "arn:w", _cluster_rows(), {}, TODAY,
                       save=lambda *a: called.append(a))
    assert not called
    assert "must be on or before 2029-02-28" in out
    assert 'value="2030-01-01"' in out  # entered value redisplayed


def test_save_rejects_unknown_target_and_bad_ticket():
    for forms, expect in (({"p_date": "2027-01-15", "p_target": "99.9"}, "target version"),
                          ({"p_date": "2027-01-15", "p_ticket": "x" * 101}, "ticket")):
        out = index.handle(_plan_event("save", forms), "arn:w", _cluster_rows(), {}, TODAY,
                           save=lambda *a: pytest.fail("should not save"))
        assert expect in out


def test_save_without_form_values_does_not_write():
    out = index.handle(_plan_event("save"), "arn:w", _cluster_rows(), {}, TODAY,
                       save=lambda *a: pytest.fail("should not save"))
    assert "didn't reach the widget" in out


def test_plan_action_for_unknown_database_does_not_write():
    event = {"save": {"account": ACCT, "key": f"arn:aws:rds:us-east-1:{ACCT}:cluster:nope"},
             "widgetContext": {"forms": {"all": {"p_date": "2027-01-15"}}}}
    out = index.handle(event, "arn:w", _cluster_rows(), {}, TODAY,
                       save=lambda *a: pytest.fail("should not save"))
    assert "no longer in the compliance table" in out


def test_plan_action_rejects_malformed_or_mismatched_targets():
    for ref in ({"account": "123", "key": CLUSTER_KEY},
                {"account": ACCT, "key": "arn:aws:rds:us-east-1:222222222222:cluster:pg13"},
                {"account": ACCT, "key": "not-an-arn"}, "string"):
        with pytest.raises(ValueError):
            index.parse_plan_action({"save": ref})


def test_remove_plan_deletes_and_status_filters_use_plan_state():
    deleted = []
    plans = {(ACCT, CLUSTER_KEY): {"PlannedUpgradeDate": "2026-08-01"}}  # overdue
    rows = _cluster_rows()
    out = index.handle(_plan_event(widgetContext={"forms": {"all": {"f_status": "overdue"}}}),
                       "arn:w", rows, plans, TODAY)
    assert "Page 1 of 1 · 2 matching" in out and "(overdue)" in out
    out = index.handle(_plan_event("clear_plan"), "arn:w", _cluster_rows(), plans, TODAY,
                       delete=lambda a, k: deleted.append((a, k)), reload=lambda: {})
    assert deleted == [(ACCT, CLUSTER_KEY)]
    assert "Planned upgrade removed." in out


def test_save_records_the_databases_resource_id():
    saved = {}
    rows = [dict(r, PlanResourceUid="cluster-ABC") if r.get("ClusterId") else r for r in _cluster_rows()]
    event = _plan_event("save", {"p_date": "2027-01-15", "p_target": "", "p_ticket": ""})
    index.handle(event, "arn:w", rows, {}, TODAY, save=lambda a, k, p: saved.update(p))
    assert saved["resource_uid"] == "cluster-ABC"


def test_edit_starts_empty_when_the_plan_was_for_an_earlier_database():
    rows = [dict(r, PlanResourceUid="cluster-NEW") if r.get("ClusterId") else r for r in _cluster_rows()]
    plans = {(ACCT, CLUSTER_KEY): {"PlannedUpgradeDate": "2027-03-01", "PlanResourceUid": "cluster-OLD",
                                   "Ticket": "OLD-1"}}
    out = index.handle(_plan_event("edit"), "arn:w", rows, plans, TODAY)
    assert "OLD-1" not in out.split("Plans that no longer match")[0]  # form isn't prefilled
    assert ">Remove plan</a>" not in out


GONE_KEY = f"arn:aws:rds:us-east-1:{ACCT}:cluster:deleted-db"


def test_leftover_plans_are_listed_with_a_remove_button():
    rows = [dict(r, PlanResourceUid="cluster-NEW") if r.get("ClusterId") else r for r in _cluster_rows()]
    plans = {(ACCT, GONE_KEY): {"PlannedUpgradeDate": "2027-01-01", "TargetVersion": "<16.4>"},
             (ACCT, CLUSTER_KEY): {"PlannedUpgradeDate": "2027-02-01", "PlanResourceUid": "cluster-OLD"}}
    leftover = index.find_leftover_plans(rows, plans)
    assert [(o["key"], o["reason"]) for o in leftover] == [
        (GONE_KEY, "database no longer exists"),
        (CLUSTER_KEY, "set on an earlier database with this name")]
    out = index.handle({}, "arn:w", rows, plans, TODAY)
    assert "Plans that no longer match a database (2)" in out
    assert "<td>deleted-db</td>" in out and "&lt;16.4&gt;" in out and "<16.4>" not in out
    assert out.count(">Remove</a>") == 2
    # The matching row no longer shows the old plan.
    assert "2027-02-01 →" not in out and "<td>2027-02-01</td>" in out


def test_leftover_plans_only_cover_accounts_that_were_read():
    plans = {("222222222222", f"arn:aws:rds:us-east-1:222222222222:db:x"): {"PlannedUpgradeDate": "2027-01-01"}}
    assert index.find_leftover_plans(_cluster_rows(), plans, account=ACCT) == []
    assert len(index.find_leftover_plans(_cluster_rows(), plans)) == 1


def test_leftover_plan_can_be_removed_but_nothing_else():
    deleted = []
    plans = {(ACCT, GONE_KEY): {"PlannedUpgradeDate": "2027-01-01"}}
    event = {"clear_plan": {"account": ACCT, "key": GONE_KEY}}
    out = index.handle(event, "arn:w", _cluster_rows(), plans, TODAY,
                       delete=lambda a, k: deleted.append((a, k)), reload=lambda: {})
    assert deleted == [(ACCT, GONE_KEY)] and "Leftover planned upgrade removed." in out
    # No such plan row: refused, nothing deleted.
    out = index.handle(event, "arn:w", _cluster_rows(), {}, TODAY,
                       delete=lambda *a: pytest.fail("should not delete"))
    assert "no longer in the compliance table" in out
    # Edit and save still need a live database.
    for action in ("edit", "save"):
        out = index.handle({action: {"account": ACCT, "key": GONE_KEY},
                            "widgetContext": {"forms": {"all": {"p_date": "2027-01-15"}}}},
                           "arn:w", _cluster_rows(), plans, TODAY,
                           save=lambda *a: pytest.fail("should not save"))
        assert "no longer in the compliance table" in out


def test_leftover_list_is_capped():
    plans = {(ACCT, f"arn:aws:rds:us-east-1:{ACCT}:db:gone{i}"): {"PlannedUpgradeDate": "2027-01-01"}
             for i in range(index.MAX_LEFTOVER_SHOWN + 3)}
    out = index.render_leftover_plans(index.find_leftover_plans([], plans), "arn:w", {})
    assert "3 more not shown" in out and out.count(">Remove</a>") == index.MAX_LEFTOVER_SHOWN


def test_unplanned_status_lists_outdated_rows_without_a_plan():
    rows = _cluster_rows()
    index.attach_plans(rows, {}, TODAY)
    f = index.validate_params(_forms(f_status="unplanned"))
    assert _names(index.apply_filters(rows, f)) == ["pg13-writer", "pg13-reader"]


# --- Email Subscribed column ------------------------------------------------

def test_email_subscribed_column_reads_stored_value():
    """The column shows the EmailSubscribed value the scanner stored; rows
       without it (written before the field existed) show false."""
    rows = [{"AccountId": "111", "ResourceName": "a", "ResourceId": "arn:a", "EmailSubscribed": "true"},
            {"AccountId": "222", "ResourceName": "b", "ResourceId": "arn:b"}]
    out = index.render_html(rows)
    assert "<th>Email Subscribed</th>" in out
    assert out.count("<td>true</td>") == 1
    assert out.count("<td>false</td>") == 1


# --- Failed-scan banner ----------------------------------------------------------

def test_banner_lists_failed_accounts_and_escapes():
    html_out = index.render_scan_banner({"FailedAccounts": [
        {"accountId": "444444444444", "error": "<AccessDenied>"}]})
    assert "Latest scan failed for 1 account(s)" in html_out
    assert "444444444444" in html_out
    assert "&lt;AccessDenied&gt;" in html_out and "<AccessDenied>" not in html_out


def test_banner_caps_the_list():
    failed = [{"accountId": str(400000000000 + i), "error": "x"} for i in range(15)]
    out = index.render_scan_banner({"FailedAccounts": failed})
    assert "and 5 more" in out


def test_banner_lists_partially_scanned_accounts_and_escapes():
    out = index.render_scan_banner({"PartialAccounts": [
        {"accountId": "666666666666", "regions": ["eu-west-1", "ap-south-1"], "error": "<SCP deny>"}],
        "PartialAccountCount": 1})
    assert "Latest scan was partial for 1 account(s)" in out
    assert "666666666666 in eu-west-1, ap-south-1" in out
    assert "&lt;SCP deny&gt;" in out and "<SCP deny>" not in out
    assert 'class="msg warn"' in out and "msg err" not in out


def test_banner_shows_failed_and_partial_together():
    out = index.render_scan_banner({
        "FailedAccounts": [{"accountId": "444444444444", "error": "AccessDenied"}],
        "PartialAccounts": [{"accountId": "666666666666", "regions": ["eu-west-1"], "error": "x"}]})
    assert out.index("msg err") < out.index("msg warn")


def test_no_banner_when_nothing_failed():
    assert index.render_scan_banner(None) == ""
    assert index.render_scan_banner({"FailedAccounts": []}) == ""
    assert index.render_scan_banner({"FailedAccounts": [], "PartialAccounts": []}) == ""


def test_handle_shows_banner_after_stylesheet():
    out = index.handle({}, "arn:fn", [], {}, index.date(2026, 8, 29),
                       scan_status={"FailedAccounts": [{"accountId": "1", "error": "e"}]})
    assert out.index(index.WIDGET_CSS) < out.index("Latest scan failed")



def test_scan_banner_uses_the_total_failed_count_when_the_list_is_capped():
    """The publisher stores at most 50 failed accounts plus FailedAccountCount."""
    status = {"FailedAccounts": [{"accountId": f"{i:012d}", "error": "AccessDenied"} for i in range(50)],
              "FailedAccountCount": 2000}
    out = index.render_scan_banner(status)
    assert "Latest scan failed for 2000 account(s)" in out
    assert f"and {2000 - index.MAX_FAILED_SHOWN} more" in out


def test_scan_banner_without_a_count_falls_back_to_the_list():
    status = {"FailedAccounts": [{"accountId": "444444444444", "error": "AccessDenied"}]}
    out = index.render_scan_banner(status)
    assert "Latest scan failed for 1 account(s)" in out and "more" not in out



# --- Performance: reads, dropdown values, render at scale ----------------------

class _FakeTable:
    def __init__(self, rows):
        self.rows = rows
        self.scans, self.queries = [], []

    def scan(self, Segment, TotalSegments, **kwargs):
        self.scans.append(Segment)
        return {"Items": [r for i, r in enumerate(self.rows) if i % TotalSegments == Segment]}

    def query(self, KeyConditionExpression, **kwargs):
        self.queries.append(KeyConditionExpression)
        account = KeyConditionExpression.get_expression()["values"][1]
        return {"Items": [r for r in self.rows if r["AccountId"] == account]}


def _scale_rows(n_accounts, per_account, clusters_per_account=2):
    rows = []
    for a in range(n_accounts):
        account = f"{a + 1:012d}"
        for i in range(per_account):
            rows.append({"AccountId": account, "ResourceId": f"arn:aws:rds:us-east-1:{account}:db:db{i}",
                         "ResourceName": f"db{i}", "ClusterId": f"c{a}-{i % clusters_per_account}",
                         "Engine": ["postgres", "mysql", "aurora-postgresql"][i % 3], "EngineVersion": "14.1",
                         "Region": ["us-east-1", "us-west-2"][i % 2], "IsEOL": "false",
                         "IsOutdatedMinor": "true" if i % 2 else "false", "IsMajorOutdated": "false",
                         "LastChecked": "2026-10-13T00:00:00Z"})
    return rows


def test_account_filter_reads_one_partition_with_query(monkeypatch):
    table = _FakeTable(_scale_rows(3, 4))
    monkeypatch.setattr(index, "COMPLIANCE_TABLE", "compliance")
    out = index.query_all("000000000002", table_factory=lambda: table)
    assert {r["AccountId"] for r in out} == {"000000000002"} and len(out) == 4
    assert table.scans == []


def test_no_account_filter_reads_everything_with_a_parallel_scan(monkeypatch):
    table = _FakeTable(_scale_rows(3, 4))
    monkeypatch.setattr(index, "COMPLIANCE_TABLE", "compliance")
    out = index.query_all("", table_factory=lambda: table)
    assert len(out) == 12 and sorted(table.scans) == list(range(index.SCAN_SEGMENTS))


def test_dropdowns_list_every_account_engine_and_region_when_one_account_is_read():
    rows = _scale_rows(1, 3)  # only account 1 was read
    status = {"Engines": ["mysql", "oracle-ee", "postgres"], "Regions": ["eu-west-1", "us-east-1"]}
    opts = index.filter_options(rows, {"account": "000000000001"}, status,
                                ["000000000001", "000000000002", "000000000003"])
    assert opts["f_account"] == ["000000000001", "000000000002", "000000000003"]
    assert opts["f_engine"] == ["mysql", "oracle-ee", "postgres"]
    assert opts["f_region"] == ["eu-west-1", "us-east-1"]
    assert opts["f_cluster"] == ["c0-0", "c0-1"]


def test_dropdowns_fall_back_to_the_rows_without_a_status_item():
    opts = index.filter_options(_scale_rows(2, 2), {}, None, None)
    assert opts["f_account"] == ["000000000001", "000000000002"]
    assert opts["f_engine"] == ["mysql", "postgres"]


def test_cluster_dropdown_waits_for_an_account_at_scale():
    rows = _scale_rows(150, 2)  # 300 clusters
    assert index.filter_options(rows, {}, None, None)["f_cluster"] == []
    one = [r for r in rows if r["AccountId"] == "000000000005"]
    assert index.filter_options(one, {"account": "000000000005"}, None, None)["f_cluster"] == ["c4-0", "c4-1"]


def test_load_account_ids(tmp_path):
    import json as _json
    path = tmp_path / "accounts.json"
    path.write_text(_json.dumps({"accounts": [{"accountId": "222222222222"}, {"accountId": "333333333333"}]}))
    assert index.load_account_ids(str(path)) == ["222222222222", "333333333333"]
    assert index.load_account_ids(str(tmp_path / "missing.json")) == []


def test_render_benchmark_20000_scale_rows():
    """Local render at 20,000 rows: filter, sort, page and build the HTML.
    Records time and peak memory; generous bounds so it fails only on a real
    regression (the widget has 60 s and 1,024 MB)."""
    import time
    import tracemalloc
    rows = _scale_rows(400, 50)
    f = index.validate_params({"widgetContext": {"forms": {"all": {}}}})
    tracemalloc.start()
    start = time.perf_counter()
    index.attach_plans(rows, {}, date(2026, 10, 13))
    html_out = index.render_page(rows, f, "arn:fn", date(2026, 10, 13),
                                 options=index.filter_options(rows, f, None, None))
    elapsed = time.perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"render 20,000 rows: {elapsed:.2f} s, peak {peak / 1e6:.0f} MB")
    assert "20000 total" in html_out
    assert elapsed < 10 and peak < 300e6
