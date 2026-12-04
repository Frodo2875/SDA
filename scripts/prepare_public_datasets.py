"""Download complete UCI releases and adapt them to SDA's supported formats.

Raw archives, checksums, full CSV/JSONL and calculated test answers stay in data/.
No datasets are automatically uploaded to the application database.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import ZipFile

SOURCES = {
    "student_performance": {
        "url": "https://archive.ics.uci.edu/static/public/320/student+performance.zip",
        "source": "https://archive.ics.uci.edu/dataset/320/student-performance",
        "doi": "10.24432/C5TG7T", "license": "CC BY 4.0",
        "archive_sha256": "82ae9d66437b9808df42e8c89d2bb179c46e9cfbcf06f38abc1d20b3b747e177",
        "tables": {"student-mat.csv": 395, "student-por.csv": 649},
    },
    "student_dropout": {
        "url": "https://archive.ics.uci.edu/static/public/697/predict+students+dropout+and+academic+success.zip",
        "source": "https://archive.ics.uci.edu/dataset/697/predict+students+dropout+and+academic+success",
        "doi": "10.24432/C5MC89", "license": "CC BY 4.0",
        "archive_sha256": "e90e55fd65ec462ae283ebeb2cca409319e3460ed898d8754f62fb35cc83a65d",
        "tables": {"data.csv": 4424},
    },
}


def safe_write(path: Path, content: bytes):
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError(f"已有文件内容不同，禁止覆盖：{path}")
    else:
        path.write_bytes(content)


def adapt(source: str, archive: bytes, destination: Path) -> dict:
    config = SOURCES[source]
    if hashlib.sha256(archive).hexdigest() != config["archive_sha256"]:
        raise ValueError("公开源压缩包校验值已改变，请核实上游版本")
    destination.mkdir(parents=True, exist_ok=True)
    safe_write(destination / "source.zip", archive)
    manifest = {**{key: value for key, value in config.items() if key != "archive_sha256"},
                "sha256": hashlib.sha256(archive).hexdigest(), "adapted": []}
    with ZipFile(BytesIO(archive)) as outer:
        # UCI 320 wraps its original archive in student.zip.
        nested = next((name for name in outer.namelist() if name.endswith("student.zip")), None)
        inner = ZipFile(BytesIO(outer.read(nested))) if nested else outer
        try:
            for name, expected in config["tables"].items():
                member = next(member for member in inner.namelist() if Path(member).name == name)
                raw = inner.read(member)
                text = raw.decode("utf-8-sig")
                rows = list(csv.DictReader(StringIO(text), delimiter=";"))
                if len(rows) != expected or not rows or None in rows[0]:
                    raise ValueError(f"源数据行数或列结构不符合预期：{name}")
                # IDs identify rows within a subject dataset, not actual people.
                rows = [{"record_id": f"{Path(name).stem}-{index:05d}", **row}
                        for index, row in enumerate(rows, 1)]
                output = StringIO()
                writer = csv.DictWriter(output, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
                csv_path = destination / name
                safe_write(csv_path, output.getvalue().encode())
                jsonl = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
                jsonl_path = destination / f"{Path(name).stem}.jsonl"
                safe_write(jsonl_path, jsonl.encode())
                manifest["adapted"].append({"file": name, "rows": len(rows), "columns": len(rows[0]),
                                             "csv_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
                                             "jsonl_sha256": hashlib.sha256(jsonl_path.read_bytes()).hexdigest()})
                answers = [{"operation": "count", "expected": len(rows)}]
                if source == "student_performance":
                    answers += [{"operation": "sum", "field": "absences", "expected": sum(int(row["absences"]) for row in rows)},
                                {"operation": "avg", "field": "G3", "expected": sum(int(row["G3"]) for row in rows) / len(rows)}]
                else:
                    counts = {target: sum(row["Target"] == target for row in rows)
                              for target in sorted({row["Target"] for row in rows})}
                    answers.append({"operation": "count", "group_by": "Target", "expected": counts})
                safe_write(destination / f"{Path(name).stem}.answers.json",
                           (json.dumps(answers, ensure_ascii=False, indent=2) + "\n").encode())
        finally:
            if inner is not outer:
                inner.close()
    safe_write(destination / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "data" / "public_datasets")
    parser.add_argument("--source", choices=["all", *SOURCES], default="all")
    args = parser.parse_args()
    for source in SOURCES if args.source == "all" else [args.source]:
        destination = args.output / source
        cached = destination / "source.zip"
        if cached.exists():
            raw = cached.read_bytes()
        else:
            request = Request(SOURCES[source]["url"], headers={"User-Agent": "SDA-dataset-test/1.0"})
            with urlopen(request, timeout=60) as response:
                raw = response.read(20 * 1024 * 1024 + 1)
            if len(raw) > 20 * 1024 * 1024:
                raise ValueError("下载大小超出预期")
        manifest = adapt(source, raw, destination)
        print(json.dumps({"source": source, "sha256": manifest["sha256"], "tables": manifest["adapted"]}), flush=True)


if __name__ == "__main__":
    main()
