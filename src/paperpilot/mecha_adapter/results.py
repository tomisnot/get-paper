"""把卡片/草稿的**固定修订**注册成 mecha 结果（L3 读面）。

两条纪律（mecha：describe 必须廉价，read 才取正文）：
- `describe` 只读身份、修订、来源操作、时间、大小——**不解码 payload**；
- `read` 才取内容；固定修订指向历史版本，对象后来改名/再改/删除都不改变它。
"""

from mecha.errors import MechaError

#: 结果 kind → 项目对象 kind（`object_revisions.kind`）。
_OBJECT_KIND = {"gp_card": "card", "gp_draft": "draft"}


def bind_results(software, repo):
    def _identity(reference) -> tuple[str | None, str, object]:
        return (_OBJECT_KIND.get(str(reference.get("kind") or "")),
                str(reference.get("id") or ""), reference.get("revision"))

    def _current_meta(kind: str, identity: str) -> dict | None:
        return repo.draft_meta(identity) if kind == "draft" else repo.card_meta(identity)

    def _current_value(kind: str, identity: str) -> dict | None:
        if kind == "draft":
            return repo.draft(int(identity) if identity.isdigit() else identity)
        paper = repo.paper(identity)
        return repo.card(paper["id"]) if paper else None

    def describe(reference):
        kind, identity, revision = _identity(reference)
        if kind is None or not identity:
            return {"availability": "corrupt", "error": "结果引用缺 kind/id"}
        if revision is not None:
            meta = repo.object_revision_meta(kind, identity, int(revision))
            if meta is not None:
                return {"availability": "available", "revision": int(revision),
                        "operation_id": meta["operation_id"],
                        "created_at": meta["created_at"], "bytes": meta["bytes"]}
            current = _current_meta(kind, identity)
            if current is None:
                return {"availability": "missing"}
            actual = int(current["revision"])
            if actual != int(revision):
                return {"availability": "expired", "revision": actual}
            return {"availability": "available", "revision": actual}
        current = _current_meta(kind, identity)
        if current is None:
            return {"availability": "missing"}
        return {"availability": "available", **current}

    def read(reference):
        kind, identity, revision = _identity(reference)
        if kind is None or not identity:
            raise MechaError("结果引用缺 kind/id", kind="bad_result_reference")
        if revision is not None:
            stored = repo.object_revision(kind, identity, int(revision))
            if stored is not None:
                return stored["value"]
            current = _current_meta(kind, identity)
            if current is None or int(current["revision"]) != int(revision):
                raise MechaError("结果修订不可用", kind="revision_unavailable",
                                 hint="该修订已被更新或对象已删除")
        value = _current_value(kind, identity)
        if value is None:
            raise MechaError("结果不存在", kind="revision_unavailable")
        return value

    for kind in _OBJECT_KIND:
        software.results.register(kind, describe=describe, read=read)
