"""场景测试：六个修复点 + 生命周期基础设施。"""

import json

import pytest

import web.wizard as mod
from web.wizard import (
    FileDraftStorage,
    MemoryDraftStorage,
    ValidationResult,
    build_wizard,
    load_wizard,
    wiz_dependency_reset,
    wiz_draft_persist,
    wiz_route_guard,
    wiz_step_snapshot,
    wiz_submit_assemble,
    wiz_validation_version,
    render_wizard,
    validate_wizard,
    metrics_wizard,
    audit_wizard,
    fallback_wizard,
    determinism_wizard,
    replay_wizard,
)


def _fill_step0(wiz):
    wiz.set_field("name", "Alice")
    wiz.set_field("email", "alice@example.com")


# --- 修复点 1：步骤按状态快照恢复 ------------------------------------------ #


def test_step_snapshot_back_navigation_keeps_first_step_values():
    wiz = build_wizard("t1")
    _fill_step0(wiz)

    # 进入第二步（离开第一步时做快照）
    decision = wiz_route_guard(wiz, 1)
    assert decision.allowed and decision.reason == "forward"

    # 第二步校验失败后回退
    failed = wiz_route_guard(wiz, 2)
    assert not failed.allowed and failed.reason == "validation_failed"
    back = wiz_route_guard(wiz, 0)
    assert back.allowed and back.reason == "back"

    # 第一步填写的内容仍在，没有被重置为默认值
    assert wiz.fields["name"].value == "Alice"
    assert wiz.fields["email"].value == "alice@example.com"
    assert wiz.step == 0
    # 快照确实登记且内容一致
    snapshot = wiz_step_snapshot(wiz, 0)
    assert snapshot.fields["name"].value == "Alice"


def test_snapshot_restore_does_not_revert_to_defaults():
    wiz = build_wizard("t1b")
    _fill_step0(wiz)
    wiz.goto_step(1)
    wiz.set_field("plan", "free")
    wiz.goto_step(0)
    assert wiz.fields["name"].value == "Alice"
    assert wiz.specs["name"].default == ""  # 默认值是空串，不能退回到它


# --- 修复点 2：草稿按本地持久化 -------------------------------------------- #


def test_draft_persist_survives_page_refresh(tmp_path):
    storage = FileDraftStorage(tmp_path)
    wiz = build_wizard("t2", storage=storage)
    _fill_step0(wiz)
    wiz_route_guard(wiz, 1)
    wiz.set_field("plan", "enterprise")
    record = wiz_draft_persist(wiz)
    assert record["step"] == 1
    assert record["fields"]["plan"]["value"] == "enterprise"

    # 模拟刷新：新进程从存储按 id 水合，回到草稿所在步而非第一步
    reloaded = load_wizard(storage, "t2")
    assert reloaded.step == 1
    assert reloaded.fields["plan"].value == "enterprise"
    assert reloaded.fields["name"].value == "Alice"
    assert reloaded.fields["plan"].version == wiz.fields["plan"].version


def test_draft_persist_to_directory_file(tmp_path):
    storage = FileDraftStorage(tmp_path)
    wiz = build_wizard("t2b", storage=storage)
    wiz.set_field("name", "Bob")
    stored = list(tmp_path.glob("draft-*.json"))
    assert len(stored) == 1
    data = json.loads(stored[0].read_text(encoding="utf-8"))
    assert data["fields"]["name"]["value"] == "Bob"


# --- 修复点 3：校验按字段版本丢弃 ------------------------------------------ #


def test_stale_async_validation_is_discarded():
    wiz = build_wizard("t3")
    wiz.set_field("name", "first")
    captured = wiz_validation_version(wiz, "name")
    assert captured == 1

    # 用户已改成第二条，旧请求才慢返回
    wiz.set_field("name", "second")
    stale = ValidationResult(field="name", version=captured, error="taken")
    outcome = wiz_validation_version(wiz, result=stale)
    assert outcome["stale"] is True
    assert outcome["applied"] is False
    assert wiz.fields["name"].error is None  # 新值没有被旧结果标错
    assert wiz.metrics["stale_discarded"] == 1

    # 当前版本的校验结果正常落地
    current = ValidationResult(field="name", version=wiz.fields["name"].version)
    ok = wiz_validation_version(wiz, result=current)
    assert ok["applied"] is True
    assert wiz.fields["name"].error is None


def test_sequential_edits_keep_only_latest_result():
    wiz = build_wizard("t3b")
    for value in ("a", "b", "c"):
        wiz.set_field("email", value)
    version_now = wiz.fields["email"].version
    # 两个在途旧结果同时返回
    wiz_validation_version(
        wiz, result=ValidationResult("email", version_now - 2, error="x")
    )
    wiz_validation_version(
        wiz, result=ValidationResult("email", version_now - 1, error="y")
    )
    assert wiz.fields["email"].error is None
    assert wiz.metrics["stale_discarded"] == 2


# --- 修复点 4：提交按全量组装 ---------------------------------------------- #


def test_submit_assembles_all_steps_not_only_current():
    wiz = build_wizard("t4")
    _fill_step0(wiz)
    wiz.goto_step(1)
    wiz.set_field("plan", "free")
    wiz.goto_step(2)
    wiz.set_field("agree", True)

    outcome = wiz_submit_assemble(wiz)
    assert outcome.accepted is True
    # 第一步字段也在 payload 中，服务端不会因缺字段拒收
    assert outcome.payload["values"]["name"] == "Alice"
    assert outcome.payload["values"]["email"] == "alice@example.com"
    assert outcome.payload["values"]["plan"] == "free"
    assert outcome.payload["values"]["agree"] is True
    assert outcome.payload["steps"][0]["name"] == "Alice"
    assert outcome.payload["steps"][2]["agree"] is True
    assert "version" in outcome.payload or "versions" in outcome.payload
    assert outcome.payload["versions"]["name"] >= 1


def test_submit_reports_missing_required_fields():
    wiz = build_wizard("t4b")
    outcome = wiz_submit_assemble(wiz)
    assert outcome.accepted is False
    assert "name" in outcome.missing and "email" in outcome.missing
    assert outcome.errors["name"] == "required"
    assert wiz.metrics["submission_rejections"] == 1


# --- 修复点 5：依赖按清空规则 ---------------------------------------------- #


def test_dependency_reset_clears_dependent_and_excludes_hidden():
    wiz = build_wizard("t5")
    _fill_step0(wiz)
    wiz.goto_step(1)
    wiz.set_field("plan", "enterprise")
    wiz.set_field("api_access", "full")
    wiz.set_field("team_size", 9)
    assert wiz.fields["api_access"].value == "full"

    # 同一步骤切换选项：依赖字段被清空
    result = wiz_dependency_reset(wiz, "plan", "free")
    assert set(result["reset"]) == {"api_access", "team_size"}
    assert "api_access" in result["hidden"]
    assert wiz.fields["api_access"].value is None
    assert wiz.fields["team_size"].value is None
    # 清空同样递增版本，旧校验作废
    assert wiz.fields["api_access"].version >= 1

    wiz.set_field("agree", True)
    outcome = wiz_submit_assemble(wiz)
    # 隐藏字段残留（None）不进提交
    assert "api_access" not in outcome.payload["values"]
    assert "api_access" in outcome.hidden_excluded
    assert outcome.accepted is True


def test_visibility_toggle_keeps_validation_clean():
    wiz = build_wizard("t5b")
    wiz.set_field("plan", "enterprise")
    wiz.set_field("api_access", "full")
    assert wiz.is_visible("api_access") is True
    wiz.set_field("plan", "team")
    assert wiz.is_visible("api_access") is False
    errors = wiz._step_errors(1)
    assert "api_access" not in errors  # 隐藏字段不参与必填校验


# --- 修复点 6：刷新按路由守卫 ---------------------------------------------- #


def test_route_guard_blocks_skip_and_redirects_refresh():
    wiz = build_wizard("t6")
    # 第一步没填，前进被拒
    denied = wiz_route_guard(wiz, 1)
    assert not denied.allowed
    assert denied.reason == "validation_failed"
    assert "name" in denied.errors

    # 不允许跳步
    _fill_step0(wiz)
    skip = wiz_route_guard(wiz, 2)
    assert not skip.allowed and skip.reason == "step_skipped"

    # 正常前进到第二步，模拟刷新恢复
    wiz_route_guard(wiz, 1)
    refresh = wiz_route_guard(wiz)
    assert refresh.allowed and refresh.reason == "refresh"
    assert refresh.step == 1


def test_route_guard_refresh_after_hydration_keeps_draft_step():
    storage = MemoryDraftStorage()
    wiz = build_wizard("t6b", storage=storage)
    _fill_step0(wiz)
    wiz_route_guard(wiz, 1)
    reloaded = load_wizard(storage, "t6b")
    decision = wiz_route_guard(reloaded)
    assert decision.allowed and decision.step == 1
    # 越过最远步的 URL 被重定向回去
    reloaded.step = 2
    bad = wiz_route_guard(reloaded)
    assert not bad.allowed and bad.reason == "refresh_redirect"
    assert bad.step == 1


# --- 基础设施函数 ----------------------------------------------------------- #


def test_render_validate_metrics_audit():
    wiz = build_wizard("t7")
    _fill_step0(wiz)
    view = render_wizard(wiz)
    assert view["step_count"] == 3
    assert view["steps"][0]["fields"][0]["name"] == "name"
    assert view["can_go_back"] is False
    assert 0 < view["progress"] <= 1

    report = validate_wizard(wiz, 0)
    assert report["valid"] is True
    report_all = validate_wizard(wiz)
    assert report_all["valid"] is False  # 后续步骤未填

    stats = metrics_wizard(wiz)
    assert stats["field_changes"] >= 2
    assert stats["validation_runs"] >= 2
    events = audit_wizard(wiz)
    assert any(e["kind"] == "set_field" for e in events)
    assert events[0]["kind"] == "build"


def test_fallback_handles_missing_and_corrupt(tmp_path):
    storage = FileDraftStorage(tmp_path)
    # 缺失：回退到全新向导
    outcome = fallback_wizard(storage, "ghost")
    assert outcome.recovered is False
    assert outcome.wizard.step == 0
    assert outcome.wizard.metrics["fallbacks"] == 1

    # 损坏：隔离坏文件后回退
    (tmp_path / "draft-broken.json").write_text("{not-json", encoding="utf-8")
    corrupt = fallback_wizard(storage, "broken")
    assert corrupt.recovered is False
    assert not (tmp_path / "draft-broken.json").exists()
    assert len(list(tmp_path.glob("draft-broken.quarantine*.json"))) == 1


def test_determinism_same_seed_same_fingerprint():
    a = determinism_wizard("seed-42")
    b = determinism_wizard("seed-42")
    c = determinism_wizard("seed-99")
    assert a["fingerprint"] == b["fingerprint"]
    assert a["canonical"] == b["canonical"]
    assert a["fingerprint"] != c["fingerprint"]
    assert a["script"] == b["script"]


def test_replay_rebuilds_equivalent_wizard():
    wiz = build_wizard("t9")
    _fill_step0(wiz)
    wiz.goto_step(1)
    wiz.set_field("plan", "free")
    wiz.goto_step(2)
    wiz.set_field("agree", True)
    wiz.assemble_submit()

    outcome = replay_wizard(wiz)
    assert outcome.fingerprint_match is True
    assert outcome.events_replayed > 0
    assert outcome.canonical == wiz.canonical_state()
    assert outcome.wizard.fields["email"].value == "alice@example.com"

    # 从纯事件列表也能重放
    from_events = replay_wizard(audit_wizard(wiz))
    assert from_events.canonical == wiz.canonical_state()


def test_int_argument_ephemeral_wizard_contract():
    # 契约测试入口：整数参数返回临时可用向导，互不串数据
    assert wiz_step_snapshot(1).step == 0
    assert wiz_draft_persist(2)["wizard_id"] == "2"
    assert isinstance(wiz_validation_version(3), dict)
    assert wiz_submit_assemble(4).accepted is False
    reset = wiz_dependency_reset(5)
    assert reset["reset"] == []
    guard = wiz_route_guard(6)
    assert guard.allowed and guard.reason == "refresh"
    for fn in (
        load_wizard,
        render_wizard,
        validate_wizard,
        metrics_wizard,
        audit_wizard,
        fallback_wizard,
        determinism_wizard,
        replay_wizard,
    ):
        assert fn(1) is not None
