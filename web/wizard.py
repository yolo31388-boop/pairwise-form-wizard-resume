"""多步表单（向导）状态恢复与校验时效模块。

修复六类问题，每类对应一个公开原语：

1. 步骤按状态快照恢复 —— ``wiz_step_snapshot``
   离开某一步时对该步字段做不可变快照；回退/重入时按快照恢复，
   前序步骤的输入不会被重置成默认值。
2. 草稿按本地持久化   —— ``wiz_draft_persist``
   每次字段变更/步骤切换都把完整草稿（值、字段版本、快照、当前步）
   写入可插拔存储（内存 / 本地文件），刷新后可整体水合。
3. 校验按字段版本丢弃 —— ``wiz_validation_version``
   每个字段带单调递增版本号，异步校验结果只在版本匹配时落地，
   慢返回的旧结果不会覆盖新值。
4. 提交按全量组装     —— ``wiz_submit_assemble``
   提交时汇总所有步骤的可见字段（含版本号），而非只取当前步。
5. 依赖按清空规则     —— ``wiz_dependency_reset``
   控制字段变更时按显式规则清空依赖字段，隐藏字段的旧值不参与提交。
6. 刷新按路由守卫     —— ``wiz_route_guard``
   前进需当前步校验通过且不得跳步；回退按快照恢复；
   刷新后按草稿恢复的步做连续性检查，不满足则重定向。

另外 9 个函数是向导生命周期/基础设施入口：
``load_wizard`` / ``build_wizard`` / ``render_wizard`` /
``validate_wizard`` / ``metrics_wizard`` / ``audit_wizard`` /
``fallback_wizard`` / ``determinism_wizard`` / ``replay_wizard``。
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

__all__ = [
    # 六个修复原语
    "wiz_step_snapshot",
    "wiz_draft_persist",
    "wiz_validation_version",
    "wiz_submit_assemble",
    "wiz_dependency_reset",
    "wiz_route_guard",
    # 生命周期 / 基础设施
    "load_wizard",
    "build_wizard",
    "render_wizard",
    "validate_wizard",
    "metrics_wizard",
    "audit_wizard",
    "fallback_wizard",
    "determinism_wizard",
    "replay_wizard",
    # 支撑类型
    "Wizard",
    "FieldSpec",
    "FieldState",
    "Snapshot",
    "ValidationResult",
    "GuardDecision",
    "SubmitOutcome",
    "FallbackOutcome",
    "ReplayOutcome",
    "DraftStorage",
    "MemoryDraftStorage",
    "FileDraftStorage",
]


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


@dataclass
class FieldState:
    """单个字段的运行时状态。

    ``version`` 是字段值版本：值每变一次（含被依赖规则清空）就 +1。
    异步校验结果携带发起时的版本，落地时必须与当前版本一致，否则丢弃。
    """

    name: str
    value: Any = None
    version: int = 0
    error: str | None = None
    touched: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "version": self.version,
            "error": self.error,
            "touched": self.touched,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldState":
        return cls(
            name=data["name"],
            value=data.get("value"),
            version=int(data.get("version", 0)),
            error=data.get("error"),
            touched=bool(data.get("touched", False)),
        )


@dataclass(frozen=True)
class FieldSpec:
    """字段静态描述。

    ``visible_when`` 为依赖可见规则，入参是全量字段值字典；
    为 ``None`` 表示始终可见。
    """

    name: str
    step: int
    required: bool = True
    default: Any = None
    visible_when: Callable[[dict[str, Any]], bool] | None = None


@dataclass(frozen=True)
class Snapshot:
    """某一步在离开时刻的不可变状态快照。"""

    step: int
    fields: dict[str, FieldState]


@dataclass(frozen=True)
class ValidationResult:
    """一次（可能是异步的）校验结果。"""

    field: str
    version: int
    error: str | None = None
    pending: bool = False


@dataclass(frozen=True)
class GuardDecision:
    """路由守卫裁决。"""

    allowed: bool
    from_step: int
    step: int
    reason: str
    errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SubmitOutcome:
    """全量组装提交的结果。"""

    accepted: bool
    payload: dict[str, Any] | None
    errors: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    hidden_excluded: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FallbackOutcome:
    """容错加载结果。"""

    wizard: "Wizard"
    recovered: bool
    reason: str


@dataclass(frozen=True)
class ReplayOutcome:
    """审计事件重放结果。"""

    wizard: "Wizard"
    events_replayed: int
    fingerprint_match: bool
    canonical: dict[str, Any]


# --------------------------------------------------------------------------- #
# 草稿存储（本地持久化的可插拔后端）
# --------------------------------------------------------------------------- #


class DraftStorage:
    """草稿存储接口。"""

    def save(self, key: str, record: dict[str, Any]) -> None:  # pragma: no cover
        raise NotImplementedError

    def load(self, key: str) -> dict[str, Any] | None:  # pragma: no cover
        raise NotImplementedError

    def delete(self, key: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def contains(self, key: str) -> bool:  # pragma: no cover
        raise NotImplementedError


class MemoryDraftStorage(DraftStorage):
    """进程内草稿存储，线程安全。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def save(self, key: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._data[str(key)] = copy.deepcopy(record)

    def load(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._data.get(str(key))
            return copy.deepcopy(record) if record is not None else None

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._data.pop(str(key), None) is not None

    def contains(self, key: str) -> bool:
        with self._lock:
            return str(key) in self._data


def _safe_key(key: str) -> str:
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(key))


class FileDraftStorage(DraftStorage):
    """基于本地 JSON 文件的草稿存储，模拟 localStorage 式持久化。"""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.directory / f"draft-{_safe_key(key)}.json"

    def save(self, key: str, record: dict[str, Any]) -> None:
        path = self._path(key)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(record, ensure_ascii=False, sort_keys=True, default=str),
            encoding="utf-8",
        )
        tmp.replace(path)

    def load(self, key: str) -> dict[str, Any] | None:
        path = self._path(key)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def delete(self, key: str) -> bool:
        path = self._path(key)
        if path.exists():
            path.unlink()
            return True
        return False

    def contains(self, key: str) -> bool:
        return self._path(key).exists()

    def quarantine(self, key: str) -> Path | None:
        """把损坏草稿隔离，避免后续加载反复失败。"""
        path = self._path(key)
        if not path.exists():
            return None
        target = path.with_suffix(".quarantine.json")
        i = 1
        while target.exists():
            target = path.with_suffix(f".quarantine-{i}.json")
            i += 1
        path.replace(target)
        return target


# 进程级默认存储：按 wizard id 共享，模拟同一浏览器下的本地持久化。
_DEFAULT_STORAGE = MemoryDraftStorage()


# --------------------------------------------------------------------------- #
# 向导形状注册表（供确定性构建 / 重放使用）
# --------------------------------------------------------------------------- #


def _demo_specs() -> tuple[list[FieldSpec], dict[str, list[str]], list[str]]:
    """三步演示向导，贴合题目叙述的业务形态。"""
    specs = [
        FieldSpec("name", step=0, required=True, default=""),
        FieldSpec("email", step=0, required=True, default=""),
        FieldSpec("phone", step=0, required=False, default=""),
        FieldSpec("plan", step=1, required=True, default="free"),
        FieldSpec(
            "api_access",
            step=1,
            required=True,
            default="",
            visible_when=lambda v: v.get("plan") == "enterprise",
        ),
        FieldSpec(
            "team_size",
            step=1,
            required=False,
            default=None,
            visible_when=lambda v: v.get("plan") in ("team", "enterprise"),
        ),
        FieldSpec("agree", step=2, required=True, default=False),
        FieldSpec("remark", step=2, required=False, default=""),
    ]
    reset_rules = {"plan": ["api_access", "team_size"]}
    titles = ["基本信息", "方案配置", "确认提交"]
    return specs, reset_rules, titles


_SHAPES: dict[str, Callable[[], tuple[list[FieldSpec], dict[str, list[str]], list[str]]]] = {
    "demo-3step": _demo_specs,
}


# --------------------------------------------------------------------------- #
# Wizard 核心
# --------------------------------------------------------------------------- #


class Wizard:
    """集中式多步表单状态机，所有公开原语都在它之上运作。"""

    def __init__(
        self,
        wizard_id: str | int = "default",
        specs: list[FieldSpec] | None = None,
        reset_rules: dict[str, list[str]] | None = None,
        titles: list[str] | None = None,
        storage: DraftStorage | None = None,
        shape: str = "demo-3step",
    ) -> None:
        self.id = str(wizard_id)
        self.shape = shape
        self.specs: dict[str, FieldSpec] = {s.name: s for s in (specs or _demo_specs()[0])}
        self.reset_rules: dict[str, list[str]] = reset_rules or {}
        step_count = max(s.step for s in self.specs.values()) + 1
        self.step_count = step_count
        self.titles = titles or [f"步骤{i + 1}" for i in range(step_count)]
        self.storage = storage if storage is not None else MemoryDraftStorage()

        self.step = 0
        self.max_reached = 0
        self.fields: dict[str, FieldState] = {
            name: FieldState(name=name, value=spec.default)
            for name, spec in self.specs.items()
        }
        self.snapshots: dict[int, Snapshot] = {}
        self.audit_log: list[dict[str, Any]] = []
        self._seq = 0
        self.metrics: dict[str, int] = {
            "steps_visited": 0,
            "field_changes": 0,
            "validation_runs": 0,
            "stale_discarded": 0,
            "validation_errors": 0,
            "snapshots_taken": 0,
            "snapshot_restores": 0,
            "draft_persists": 0,
            "dependency_resets": 0,
            "guard_denied": 0,
            "submissions": 0,
            "submissions_accepted": 0,
            "submission_rejections": 0,
            "fallbacks": 0,
            "replays": 0,
        }
        self._lock = threading.RLock()
        self._audit(
            "build",
            wizard_id=self.id,
            detail={"shape": self.shape, "step_count": step_count},
        )

    # ----- 基础查询 -------------------------------------------------------- #

    def field_values(self) -> dict[str, Any]:
        return {name: fs.value for name, fs in self.fields.items()}

    def is_visible(self, name: str, values: dict[str, Any] | None = None) -> bool:
        spec = self.specs[name]
        if spec.visible_when is None:
            return True
        return bool(spec.visible_when(self.field_values() if values is None else values))

    def step_fields(self, step: int) -> list[FieldSpec]:
        return [s for s in self.specs.values() if s.step == step]

    # ----- 审计 / 指标 ----------------------------------------------------- #

    def _audit(self, kind: str, **detail: Any) -> dict[str, Any]:
        event = {"seq": self._seq, "kind": kind, "step": self.step, **detail}
        self._seq += 1
        self.audit_log.append(event)
        return event

    # ----- 字段版本化写入（修复点 3/5 的底座） ------------------------------ #

    def set_field(
        self,
        name: str,
        value: Any,
        *,
        apply_rules: bool = True,
        persist: bool = True,
    ) -> list[str]:
        """写入字段值并递增字段版本。

        版本递增后，任何在途的旧异步校验结果都会在落地时被丢弃。
        返回被依赖规则清空的字段名列表。
        """
        with self._lock:
            if name not in self.fields:
                raise KeyError(f"unknown field: {name}")
            fs = self.fields[name]
            fs.value = value
            fs.version += 1
            fs.touched = True
            fs.error = None  # 新值面前旧错误一律失效
            self.metrics["field_changes"] += 1
            self._audit("set_field", field=name, value=value, version=fs.version)

            reset: list[str] = []
            if apply_rules:
                reset = self._apply_dependency_reset(name)
            if persist:
                self.persist_draft()
            return reset

    def _apply_dependency_reset(self, controller: str) -> list[str]:
        """控制字段变更后，按清空规则重置依赖字段。"""
        dependents = self.reset_rules.get(controller, [])
        reset: list[str] = []
        for dep in dependents:
            if dep not in self.fields:
                continue
            fs = self.fields[dep]
            fs.value = None
            fs.version += 1  # 清空也是一次值变更，旧校验同样作废
            fs.error = None
            fs.touched = False
            reset.append(dep)
        if reset:
            self.metrics["dependency_resets"] += len(reset)
            self._audit("dependency_reset", controller=controller, reset=reset)
        return reset

    # ----- 校验版本丢弃（修复点 3） ---------------------------------------- #

    def apply_validation(self, result: ValidationResult) -> dict[str, Any]:
        """落地一条校验结果；版本不匹配则丢弃。"""
        with self._lock:
            fs = self.fields.get(result.field)
            if fs is None:
                raise KeyError(f"unknown field: {result.field}")
            outcome = {
                "field": result.field,
                "applied": False,
                "stale": False,
                "version": result.version,
                "current_version": fs.version,
                "error": result.error,
            }
            if result.version != fs.version:
                outcome["stale"] = True
                self.metrics["stale_discarded"] += 1
                self._audit(
                    "validation_discarded",
                    field=result.field,
                    sent_version=result.version,
                    current_version=fs.version,
                )
                return outcome
            if result.pending:
                self._audit("validation_pending", field=result.field, version=result.version)
                return outcome
            fs.error = result.error
            outcome["applied"] = True
            if result.error:
                self.metrics["validation_errors"] += 1
            self._audit(
                "validation_applied",
                field=result.field,
                version=result.version,
                error=result.error,
            )
            self.persist_draft()
            return outcome

    # ----- 步骤快照（修复点 1） -------------------------------------------- #

    def take_snapshot(self, step: int | None = None) -> Snapshot:
        with self._lock:
            step = self.step if step is None else step
            snap_fields = {
                name: copy.deepcopy(fs)
                for name, fs in self.fields.items()
                if self.specs[name].step == step
            }
            snapshot = Snapshot(step=step, fields=snap_fields)
            self.snapshots[step] = snapshot
            self.metrics["snapshots_taken"] += 1
            self._audit("snapshot", snapshot_step=step, fields=sorted(snap_fields))
            self.persist_draft()
            return snapshot

    def restore_snapshot(self, step: int) -> bool:
        with self._lock:
            snapshot = self.snapshots.get(step)
            if snapshot is None:
                return False
            for name, fs in snapshot.fields.items():
                self.fields[name] = copy.deepcopy(fs)
            self.metrics["snapshot_restores"] += 1
            self._audit("snapshot_restore", snapshot_step=step)
            return True

    # ----- 同步校验 -------------------------------------------------------- #

    @staticmethod
    def _is_empty(value: Any) -> bool:
        return value is None or value == "" or value == [] or value == {}

    def _step_errors(self, step: int, *, require_touched: bool = False) -> dict[str, str]:
        errors: dict[str, str] = {}
        values = self.field_values()
        for spec in self.step_fields(step):
            if spec.visible_when is not None and not spec.visible_when(values):
                continue  # 隐藏字段不参与校验
            fs = self.fields[spec.name]
            if spec.required and self._is_empty(fs.value):
                errors[spec.name] = "required"
            elif require_touched and spec.required and not fs.touched:
                # 前进守卫：沿用默认值不算"用户已填"，必须实际触达
                errors[spec.name] = "untouched"
            elif spec.name == "email" and fs.value and "@" not in str(fs.value):
                errors[spec.name] = "invalid_email"
            elif spec.name == "agree" and not fs.value:
                errors[spec.name] = "must_agree"
        return errors

    def validate_step(self, step: int | None = None) -> dict[str, Any]:
        """对一步（或全部步）做同步校验，错误经版本通道落地。"""
        with self._lock:
            targets = range(self.step_count) if step is None else [step]
            report: dict[int, dict[str, str | None]] = {}
            valid = True
            for target in targets:
                errors = self._step_errors(target)
                step_report: dict[str, str | None] = {}
                for spec in self.step_fields(target):
                    err = errors.get(spec.name)
                    version = self.fields[spec.name].version
                    self.apply_validation(
                        ValidationResult(spec.name, version, error=err)
                    )
                    step_report[spec.name] = err
                report[target] = step_report
                valid = valid and not errors
                self.metrics["validation_runs"] += 1
            self._audit("validate", steps=list(targets), valid=valid)
            self.persist_draft()
            return {"valid": valid, "steps": report}

    # ----- 路由守卫（修复点 6） -------------------------------------------- #

    def goto_step(self, target: int) -> GuardDecision:
        with self._lock:
            if not isinstance(target, int) or not (0 <= target < self.step_count):
                self.metrics["guard_denied"] += 1
                decision = GuardDecision(
                    False, self.step, self.step, "out_of_range"
                )
                self._audit("guard_denied", target=target, reason=decision.reason)
                return decision

            if target == self.step:
                return GuardDecision(True, self.step, self.step, "refresh")

            if target < self.step:
                # 回退：先快照当前步，再按目标步快照恢复
                self.take_snapshot(self.step)
                previous = self.step
                self.step = target
                self.restore_snapshot(target)
                self._audit("goto", from_step=previous, to_step=target, mode="back")
                self.persist_draft()
                return GuardDecision(True, previous, target, "back")

            # 前进：不允许跳步
            if target > self.max_reached + 1:
                self.metrics["guard_denied"] += 1
                decision = GuardDecision(
                    False, self.step, self.step, "step_skipped"
                )
                self._audit("guard_denied", target=target, reason=decision.reason)
                return decision

            # 前进：当前步必须校验通过（必填字段需实际触达，默认值不算）
            errors = self._step_errors(self.step, require_touched=True)
            if errors:
                self.metrics["guard_denied"] += 1
                for name, err in errors.items():
                    self.apply_validation(
                        ValidationResult(name, self.fields[name].version, error=err)
                    )
                decision = GuardDecision(
                    False, self.step, self.step, "validation_failed", errors=errors
                )
                self._audit(
                    "guard_denied", target=target, reason=decision.reason, errors=errors
                )
                return decision

            self.take_snapshot(self.step)
            previous = self.step
            self.step = target
            self.max_reached = max(self.max_reached, target)
            self.metrics["steps_visited"] += 1
            self.restore_snapshot(target)  # 重访旧步时恢复其快照
            self._audit("goto", from_step=previous, to_step=target, mode="forward")
            self.persist_draft()
            return GuardDecision(True, previous, target, "forward")

    def next(self) -> GuardDecision:
        return self.goto_step(self.step + 1)

    def back(self) -> GuardDecision:
        return self.goto_step(self.step - 1)

    # ----- 草稿持久化（修复点 2） ------------------------------------------ #

    def to_record(self) -> dict[str, Any]:
        return {
            "wizard_id": self.id,
            "shape": self.shape,
            "step": self.step,
            "max_reached": self.max_reached,
            "fields": {name: fs.to_dict() for name, fs in self.fields.items()},
            "snapshots": {
                str(step): {name: fs.to_dict() for name, fs in snapshot.fields.items()}
                for step, snapshot in self.snapshots.items()
            },
            "metrics": dict(self.metrics),
        }

    def persist_draft(self) -> dict[str, Any]:
        record = self.to_record()
        self.storage.save(self.id, record)
        self.metrics["draft_persists"] += 1
        self._audit("draft_persist", step=self.step)
        return record

    @classmethod
    def from_record(
        cls, record: dict[str, Any], storage: DraftStorage | None = None
    ) -> "Wizard":
        shape = record.get("shape", "demo-3step")
        builder = _SHAPES.get(shape, _demo_specs)
        specs, reset_rules, titles = builder()
        wizard = cls(
            wizard_id=record["wizard_id"],
            specs=specs,
            reset_rules=reset_rules,
            titles=titles,
            storage=storage if storage is not None else MemoryDraftStorage(),
            shape=shape,
        )
        wizard.step = int(record.get("step", 0))
        wizard.max_reached = int(record.get("max_reached", wizard.step))
        for name, data in record.get("fields", {}).items():
            if name in wizard.fields:
                wizard.fields[name] = FieldState.from_dict(data)
        snapshots: dict[int, Snapshot] = {}
        for step_key, snap in record.get("snapshots", {}).items():
            step = int(step_key)
            snapshots[step] = Snapshot(
                step=step,
                fields={
                    name: FieldState.from_dict(data)
                    for name, data in snap.items()
                    if name in wizard.fields
                },
            )
        wizard.snapshots = snapshots
        if isinstance(record.get("metrics"), dict):
            for key, value in record["metrics"].items():
                if key in wizard.metrics:
                    wizard.metrics[key] = int(value)
        wizard._audit("hydrate", step=wizard.step, max_reached=wizard.max_reached)
        return wizard

    # ----- 全量组装提交（修复点 4） ---------------------------------------- #

    def assemble_submit(self) -> SubmitOutcome:
        with self._lock:
            self.metrics["submissions"] += 1
            values = self.field_values()
            all_errors: dict[str, str] = {}
            missing: list[str] = []
            for step in range(self.step_count):
                for name, err in self._step_errors(step).items():
                    all_errors[name] = err
                    if err == "required":
                        missing.append(name)

            hidden = [
                name
                for name, spec in self.specs.items()
                if spec.visible_when is not None and not spec.visible_when(values)
            ]
            # 隐藏字段（可能残留旧值）显式排除，不进 payload
            visible_values = {
                name: fs.value for name, fs in self.fields.items() if name not in hidden
            }
            payload = {
                "wizard_id": self.id,
                "values": visible_values,
                "versions": {
                    name: fs.version for name, fs in self.fields.items() if name not in hidden
                },
                "steps": {
                    step: {
                        spec.name: self.fields[spec.name].value
                        for spec in self.step_fields(step)
                        if spec.name not in hidden
                    }
                    for step in range(self.step_count)
                },
                "meta": {
                    "step_count": self.step_count,
                    "field_count": len(visible_values),
                    "hidden_excluded": hidden,
                    "sequence": self._seq,
                },
            }
            accepted = not all_errors
            if accepted:
                self.metrics["submissions_accepted"] += 1
                self._audit("submit", accepted=True, fields=sorted(visible_values))
            else:
                self.metrics["submission_rejections"] += 1
                self._audit("submit", accepted=False, errors=all_errors, missing=missing)
            self.persist_draft()
            return SubmitOutcome(
                accepted=accepted,
                payload=payload,
                errors=all_errors,
                missing=missing,
                hidden_excluded=hidden,
            )

    # ----- 渲染视图模型 ---------------------------------------------------- #

    def render(self, step: int | None = None) -> dict[str, Any]:
        with self._lock:
            current = self.step if step is None else step
            values = self.field_values()
            steps_view = []
            for index in range(self.step_count):
                fields_view = []
                for spec in self.step_fields(index):
                    fs = self.fields[spec.name]
                    visible = (
                        spec.visible_when is None
                        or bool(spec.visible_when(values))
                    )
                    fields_view.append(
                        {
                            "name": spec.name,
                            "value": fs.value,
                            "version": fs.version,
                            "error": fs.error,
                            "touched": fs.touched,
                            "required": spec.required,
                            "visible": visible,
                        }
                    )
                steps_view.append(
                    {
                        "index": index,
                        "title": self.titles[index],
                        "fields": fields_view,
                        "valid": not self._step_errors(index),
                    }
                )
            return {
                "wizard_id": self.id,
                "step": current,
                "step_count": self.step_count,
                "max_reached": self.max_reached,
                "steps": steps_view,
                "can_go_back": current > 0,
                "can_go_next": current < self.step_count - 1,
                "can_submit": all(
                    not self._step_errors(index) for index in range(self.step_count)
                ),
                "progress": (current + 1) / self.step_count,
            }

    # ----- 确定性指纹 / 重放支持 ------------------------------------------- #

    def canonical_state(self) -> dict[str, Any]:
        record = self.to_record()
        # 指标/审计含运行次数信息，不参与身份指纹；只看业务状态
        record.pop("metrics", None)
        return record

    def fingerprint(self) -> str:
        body = json.dumps(
            self.canonical_state(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(body.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 参数规整：公开函数同时接受 Wizard / int / str / dict
# --------------------------------------------------------------------------- #


def _coerce_wizard(wizard: Any) -> Wizard:
    if isinstance(wizard, Wizard):
        return wizard
    if isinstance(wizard, (int, str)):
        # 临时向导使用私有存储，单次调用的副作用不外溢
        return build_wizard(wizard_id=wizard)
    if isinstance(wizard, dict):
        return build_wizard(wizard)
    raise TypeError(f"cannot coerce into Wizard: {type(wizard)!r}")


# --------------------------------------------------------------------------- #
# 六个修复原语
# --------------------------------------------------------------------------- #


def wiz_step_snapshot(wizard: Any, step: int | None = None) -> Snapshot:
    """修复点 1：对指定步（默认当前步）做状态快照并登记。"""
    wiz = _coerce_wizard(wizard)
    return wiz.take_snapshot(step)


def wiz_draft_persist(
    wizard: Any, storage: DraftStorage | None = None
) -> dict[str, Any]:
    """修复点 2：把完整草稿写入本地持久化存储，返回可水合的草稿记录。"""
    wiz = _coerce_wizard(wizard)
    if storage is not None:
        wiz.storage = storage
    return wiz.persist_draft()


def wiz_validation_version(
    wizard: Any,
    field: str | None = None,
    result: ValidationResult | None = None,
    *,
    version: int | None = None,
    error: str | None = None,
) -> Any:
    """修复点 3：校验按字段版本丢弃。

    - 只传 ``field``：返回该字段当前版本（发起异步校验前捕获）。
    - 传入 ``ValidationResult`` 或 ``version``/``error``：按版本落地，
      版本不匹配的旧结果被丢弃。
    - 不传 ``field``：返回全量字段版本表。
    """
    wiz = _coerce_wizard(wizard)
    if result is None and version is not None:
        if field is None:
            raise ValueError("field is required when applying a versioned result")
        result = ValidationResult(field=field, version=version, error=error)
    if result is not None:
        return wiz.apply_validation(result)
    if field is None:
        return {name: fs.version for name, fs in wiz.fields.items()}
    return wiz.fields[field].version


def wiz_submit_assemble(wizard: Any) -> SubmitOutcome:
    """修复点 4：按全量步骤组装提交 payload，隐藏字段与缺失一并报告。"""
    wiz = _coerce_wizard(wizard)
    return wiz.assemble_submit()


def wiz_dependency_reset(
    wizard: Any, controller: str | None = None, value: Any = None
) -> dict[str, Any]:
    """修复点 5：写入控制字段并按清空规则重置依赖字段。"""
    wiz = _coerce_wizard(wizard)
    if controller is None:
        return {
            "controller": None,
            "value": None,
            "reset": [],
            "hidden": [],
            "values": wiz.field_values(),
        }
    reset = wiz.set_field(controller, value)
    hidden = [
        name
        for name in reset
        if not wiz.is_visible(name)
    ]
    return {
        "controller": controller,
        "value": value,
        "reset": reset,
        "hidden": hidden,
        "values": wiz.field_values(),
    }


def wiz_route_guard(wizard: Any, target: int | None = None) -> GuardDecision:
    """修复点 6：路由守卫。

    - 前进不得跳步且当前步必须校验通过；
    - 回退按目标步快照恢复；
    - ``target`` 为空表示刷新当前路由，按恢复后的状态做连续性检查。
    """
    wiz = _coerce_wizard(wizard)
    if target is None:
        # 刷新场景：URL 指向的步不能越过草稿里到达过的最远步
        if wiz.step > wiz.max_reached:
            redirect = wiz.max_reached
            wiz.step = redirect
            return GuardDecision(False, redirect, redirect, "refresh_redirect")
        return GuardDecision(True, wiz.step, wiz.step, "refresh")
    return wiz.goto_step(target)


# --------------------------------------------------------------------------- #
# 生命周期 / 基础设施
# --------------------------------------------------------------------------- #


def build_wizard(config: Any = None, **options: Any) -> Wizard:
    """构建向导。

    接受：无参（演示向导）、int/str（作为 id）、dict 配置、FieldSpec 列表。
    """
    if config is None and not options:
        return Wizard()
    if isinstance(config, Wizard):
        return config
    if isinstance(config, (int, str)):
        options.setdefault("wizard_id", config)
        config = None
    if isinstance(config, list):
        options["specs"] = config
        config = None
    if isinstance(config, dict):
        options = {**config, **options}

    wizard_id = options.pop("wizard_id", options.pop("id", "default"))
    storage = options.pop("storage", None)
    shape = options.pop("shape", "demo-3step")
    specs = options.pop("specs", None)
    reset_rules = options.pop("reset_rules", None)
    titles = options.pop("titles", None)

    if specs is None or reset_rules is None or titles is None:
        default_specs, default_rules, default_titles = _SHAPES.get(
            shape, _demo_specs
        )()
        specs = specs if specs is not None else default_specs
        reset_rules = reset_rules if reset_rules is not None else default_rules
        titles = titles if titles is not None else default_titles
    return Wizard(
        wizard_id=wizard_id,
        specs=specs,
        reset_rules=reset_rules,
        titles=titles,
        storage=storage,
        shape=shape,
    )


def load_wizard(
    source: Any, wizard_id: str | int | None = None, *, storage: DraftStorage | None = None
) -> Wizard:
    """从持久化草稿加载（水合）向导；草稿缺失时走兜底新建。"""
    if isinstance(source, Wizard):
        return source

    if isinstance(source, DraftStorage):
        store = source
        if wizard_id is None:
            raise ValueError("wizard_id is required when loading from storage")
    elif isinstance(source, (str, Path)) and Path(source).exists() and Path(source).is_dir():
        store = FileDraftStorage(source)
        if wizard_id is None:
            raise ValueError("wizard_id is required when loading from a directory")
    else:
        # int/str 作为 wizard id，使用进程默认存储
        wizard_id = source if wizard_id is None else wizard_id
        store = storage if storage is not None else _DEFAULT_STORAGE

    record = store.load(str(wizard_id))
    if record is None:
        wiz = build_wizard(wizard_id=wizard_id, storage=store)
        wiz._audit("draft_missing", wizard_id=str(wizard_id))
        return wiz
    return Wizard.from_record(record, storage=store)


def render_wizard(wizard: Any, step: int | None = None) -> dict[str, Any]:
    """生成向导渲染视图模型。"""
    return _coerce_wizard(wizard).render(step)


def validate_wizard(wizard: Any, step: int | None = None) -> dict[str, Any]:
    """同步校验一步或全部步，错误经字段版本通道落地。"""
    return _coerce_wizard(wizard).validate_step(step)


def metrics_wizard(wizard: Any) -> dict[str, int]:
    """返回向导运行指标。"""
    return dict(_coerce_wizard(wizard).metrics)


def audit_wizard(wizard: Any) -> list[dict[str, Any]]:
    """返回审计事件列表（副本）。"""
    return copy.deepcopy(_coerce_wizard(wizard).audit_log)


def fallback_wizard(
    source: Any,
    wizard_id: str | int | None = None,
    *,
    storage: DraftStorage | None = None,
    reason: str | None = None,
) -> FallbackOutcome:
    """容错加载：草稿缺失/损坏时隔离坏数据并回退到全新向导。"""
    if isinstance(source, FileDraftStorage):
        store = source
        wid = str(wizard_id)
        try:
            record = store.load(wid)
        except (json.JSONDecodeError, OSError):
            record = None
        if record is None:
            quarantined = store.quarantine(wid)
            wiz = build_wizard(wizard_id=wid, storage=store)
            wiz.metrics["fallbacks"] += 1
            wiz._audit(
                "fallback",
                reason=reason or "corrupt_or_missing_draft",
                quarantined=str(quarantined) if quarantined else None,
            )
            return FallbackOutcome(wiz, recovered=False, reason="corrupt_or_missing_draft")
        wiz = Wizard.from_record(record, storage=store)
        return FallbackOutcome(wiz, recovered=True, reason="draft_recovered")

    if isinstance(source, DraftStorage):
        record = source.load(str(wizard_id))
        if record is None:
            wiz = build_wizard(wizard_id=wizard_id, storage=source)
            wiz.metrics["fallbacks"] += 1
            wiz._audit("fallback", reason=reason or "missing_draft")
            return FallbackOutcome(wiz, recovered=False, reason="missing_draft")
        return FallbackOutcome(
            Wizard.from_record(record, storage=source),
            recovered=True,
            reason="draft_recovered",
        )

    # int/str id：默认存储上做兜底
    wid = source if wizard_id is None else wizard_id
    store = storage if storage is not None else _DEFAULT_STORAGE
    record = store.load(str(wid))
    if record is None:
        wiz = build_wizard(wizard_id=wid, storage=store)
        wiz.metrics["fallbacks"] += 1
        wiz._audit("fallback", reason=reason or "missing_draft")
        return FallbackOutcome(wiz, recovered=False, reason="missing_draft")
    return FallbackOutcome(
        Wizard.from_record(record, storage=store),
        recovered=True,
        reason="draft_recovered",
    )


def determinism_wizard(seed: Any) -> dict[str, Any]:
    """同一 seed 确定性地构建并驱动向导，返回可复现的指纹与脚本。

    全程不使用时钟、随机数或对象 id，两次调用结果逐字节一致。
    """
    token = str(seed)
    wiz = build_wizard(wizard_id=f"det-{token}")
    script: list[dict[str, Any]] = []

    def do(event: dict[str, Any]) -> None:
        script.append(event)

    do({"op": "set_field", "field": "name", "value": f"user-{token}"})
    wiz.set_field("name", f"user-{token}")
    do({"op": "set_field", "field": "email", "value": f"u-{token}@example.com"})
    wiz.set_field("email", f"u-{token}@example.com")
    # sha256 派生号码：避免内建 hash 的进程级随机化，保证可复现
    digest = int(hashlib.sha256(token.encode("utf-8")).hexdigest(), 16)
    do({"op": "set_field", "field": "phone", "value": f"139{digest % 10**8:08d}"})
    wiz.set_field("phone", f"139{digest % 10**8:08d}")

    do({"op": "goto", "target": 1})
    wiz.goto_step(1)
    do({"op": "set_field", "field": "plan", "value": "enterprise"})
    wiz.set_field("plan", "enterprise")
    do({"op": "set_field", "field": "api_access", "value": "full"})
    wiz.set_field("api_access", "full")
    do({"op": "set_field", "field": "team_size", "value": 7})
    wiz.set_field("team_size", 7)

    do({"op": "goto", "target": 2})
    wiz.goto_step(2)
    do({"op": "set_field", "field": "agree", "value": True})
    wiz.set_field("agree", True)
    do({"op": "set_field", "field": "remark", "value": "deterministic"})
    wiz.set_field("remark", "deterministic")
    do({"op": "validate_all"})
    wiz.validate_step()

    canonical = wiz.canonical_state()
    return {
        "seed": token,
        "fingerprint": wiz.fingerprint(),
        "canonical": canonical,
        "script": script,
    }


def replay_wizard(events: Any, *, storage: DraftStorage | None = None) -> ReplayOutcome:
    """按审计事件（或既有向导的审计日志）重放出一个等价新向导。"""
    if isinstance(events, Wizard):
        source = events
        event_list = source.audit_log
        source_fingerprint = source.fingerprint()
    elif isinstance(events, list):
        source = None
        event_list = events
        source_fingerprint = None
    else:
        # int/str：没有事件可重放，返回全新临时向导并记录一次 replay 指标
        wiz = build_wizard(wizard_id=events)
        wiz.metrics["replays"] += 1
        wiz._audit("replay", events=0)
        return ReplayOutcome(wiz, 0, False, wiz.canonical_state())

    wiz: Wizard | None = None
    replayed = 0
    for event in event_list:
        kind = event.get("kind")
        if kind == "build":
            shape = event.get("detail", {}).get("shape", "demo-3step")
            wiz = build_wizard(
                wizard_id=event.get("wizard_id", "replay"),
                shape=shape,
                storage=storage,
            )
            replayed += 1
        elif wiz is None:
            continue
        elif kind == "set_field":
            wiz.set_field(event["field"], event.get("value"))
            replayed += 1
        elif kind == "goto":
            wiz.goto_step(event["to_step"])
            replayed += 1
        elif kind == "validation_applied":
            wiz.apply_validation(
                ValidationResult(
                    field=event["field"],
                    version=event["version"],
                    error=event.get("error"),
                )
            )
            replayed += 1
        elif kind == "submit":
            wiz.assemble_submit()
            replayed += 1
        # snapshot / persist / reset 等派生事件由上述操作重新产生，跳过

    if wiz is None:
        wiz = build_wizard(storage=storage)
    wiz.metrics["replays"] += 1
    wiz._audit("replay", events=replayed)

    match = source_fingerprint is not None and wiz.fingerprint() == source_fingerprint
    return ReplayOutcome(wiz, replayed, match, wiz.canonical_state())
