import os
import yaml


class ConfigError(Exception):
    pass


def _deep_merge(base, over):
    """dict 递归合并，列表/标量直接覆盖（extends 用）。"""
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, raw, path):
        self.path = path
        self.raw = raw
        self.window = raw.get("window", {}) or {}
        self.target = raw.get("target", {}) or {}
        self.regions = raw.get("regions", {}) or {}
        self.send = raw.get("send", {}) or {}
        self.limits = raw.get("limits", {}) or {}
        self.tasks = raw.get("tasks", []) or []
        self.forbidden = raw.get("forbidden", []) or []
        self.liujie = raw.get("liujie", {}) or {}
        # 共享台账（PostgreSQL）：主机 + 虚拟机多任务共用一份争霸数据。
        # 缺失整段 = 不启用，本地 jsonl 照旧写（见 ledgerdb.py）。
        self.ledger_db = raw.get("ledger_db", {}) or {}
        self.heishi = raw.get("heishi", {}) or {}
        self.equip = raw.get("equip", {}) or {}
        self.zhenling = raw.get("zhenling", {}) or {}
        self.zhenfa = raw.get("zhenfa", {}) or {}
        self.paiwei = raw.get("paiwei", {}) or {}
        self.worldboss = raw.get("worldboss", {}) or {}
        self.zhengba = raw.get("zhengba", {}) or {}
        self.xixing = raw.get("xixing", {}) or {}
        self.jiuzhou = raw.get("jiuzhou", {}) or {}
        self.luandou = raw.get("luandou", {}) or {}
        self.letai = raw.get("letai", {}) or {}   # 擂台赛（2026-11-29 用户）
        self.wanling = raw.get("wanling", {}) or {}  # 万灵墟域探索（2026-12-08）

    @classmethod
    def load(cls, path, _depth=0):
        """读配置；支持 `extends: 另一份.yaml` 做继承（同机跑第二个号用）。

        第二个号只有窗口 pid / state_dir / 端口几处不同，没必要复制一份 600 行
        的 config.yaml 各自漂移：config2.yaml 写 extends: config.yaml 再覆盖差异项，
        基础文件改了它自动跟着变（2026-11-26）。
        """
        if not os.path.exists(path):
            raise ConfigError("配置文件不存在: %s" % path)
        path = os.path.abspath(path)
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        base_ref = raw.pop("extends", None)
        if base_ref:
            if _depth >= 4:
                raise ConfigError("extends 嵌套过深，疑似循环引用: %s" % path)
            base_path = base_ref if os.path.isabs(str(base_ref)) else os.path.join(
                os.path.dirname(path), str(base_ref))
            base = cls.load(base_path, _depth + 1)
            raw = _deep_merge(base.raw, raw)
        cfg = cls(raw, path)
        cfg._validate()
        return cfg

    def _validate(self):
        for key in ("title", "messages", "composer"):
            if key not in self.regions:
                raise ConfigError("regions 缺少 %r" % key)
            self.region(key)
        if not self.target.get("title_contains"):
            raise ConfigError("target.title_contains 为空，无法做发送前会话校验")
        seen = set()
        for task in self.tasks:
            for req_field in ("name", "command"):
                if not task.get(req_field):
                    raise ConfigError("任务必须包含 %s: %r" % (req_field, task))
            if task["name"] in seen:
                raise ConfigError("任务名重复: %s" % task["name"])
            seen.add(task["name"])
            if not task.get("interval_sec") and not task.get("at"):
                raise ConfigError("任务 %s 既没有 interval_sec 也没有 at" % task["name"])

    def region(self, name):
        if name not in self.regions:
            raise ConfigError("regions 缺少 %r" % name)
        r = self.regions[name]
        return (float(r["x0"]), float(r["y0"]), float(r["x1"]), float(r["y1"]))

    @property
    def state_dir(self):
        # paths.state_dir 可覆盖（同机第二个号用 .wxmacro2，台账/状态完全隔离）
        override = (self.raw.get("paths") or {}).get("state_dir")
        if override:
            override = str(override)
            return override if os.path.isabs(override) else os.path.join(
                os.path.dirname(self.path), override)
        return os.path.join(os.path.dirname(self.path), ".wxmacro")
