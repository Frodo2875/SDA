"""Recognize explicit student identifiers and identity pairs in source records."""

import re


STUDENT_ID = re.compile(r"(?<![A-Za-z0-9_-])S\d+(?![A-Za-z0-9_-])", re.I)
_LABELED_ID = re.compile(r"(?:学号|工号|student[ _-]?id)\s*[:：=]?\s*([A-Za-z0-9_-]{2,64})", re.I)
_NAME = re.compile(r"[\u4e00-\u9fff·]{2,8}|[A-Za-z][A-Za-z .'-]{1,59}")
_SOURCE_PAIR = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<id>S\d+)(?:[ \t]+(?:的)?|[，,、:：|]+\s*)"
    r"(?:(?:学生)?姓名\s*[:：]?\s*)?"
    r"(?P<name>[\u4e00-\u9fff·]{2,6}?)(?=在|于|的|担任|参加|负责|获得|来自|就读|[\s，。；、,;:：|）)]|$)",
    re.I,
)
_LABELED_PAIR = re.compile(
    r"(?:学号|student[ _-]?id)\s*[:：=]?\s*(?P<id>[A-Za-z0-9_-]{2,64})"
    r"[ \t,，、；;|]+(?:学生姓名|姓名|name)\s*[:：=]?\s*"
    r"(?P<name>[\u4e00-\u9fff·]{2,8}|[A-Za-z][A-Za-z .'-]{1,59})(?=[ \t,，。；;|\r\n]|$)",
    re.I,
)


def explicit_student_ids(text: str) -> set[str]:
    return {match.upper() for match in (*STUDENT_ID.findall(text), *_LABELED_ID.findall(text))}


def student_identity(student_id: object, name: object) -> dict | None:
    identifier, label = str(student_id or "").strip().upper(), str(name or "").strip()
    if re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,63}", identifier) and _NAME.fullmatch(label):
        return {"student_id": identifier, "name": label}
    return None


def source_identities(text: str) -> list[dict]:
    return [identity for pattern in (_SOURCE_PAIR, _LABELED_PAIR) for match in pattern.finditer(text)
            if (identity := student_identity(match["id"], match["name"]))]


def student_passages(text: str, student_id: str) -> str:
    """Keep sentences with an explicit subject and exclude other students' records."""
    identifier = student_id.upper()
    exact = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(identifier)}(?![A-Za-z0-9_-])", re.I)
    selected = []
    for sentence in re.split(r"[\n\r]+|(?<=[。！？；;])", text):
        if not exact.search(sentence) or (not STUDENT_ID.fullmatch(identifier)
                                          and identifier not in explicit_student_ids(sentence)):
            continue
        identities = explicit_student_ids(sentence)
        if identities - {identifier}:
            # A paragraph can keep adjacent student records in the same chunk.
            starts = sorted({match.start() for match in STUDENT_ID.finditer(sentence)}
                            | {match.start(1) for match in _LABELED_ID.finditer(sentence)}
                            | {match.start() for match in exact.finditer(sentence)})
            parts = [sentence[start:end] for start, end in zip(starts, [*starts[1:], len(sentence)])]
            selected.extend(part.strip() for part in parts if exact.match(part))
        else:
            selected.append(sentence.strip())
    return " ".join(selected)
