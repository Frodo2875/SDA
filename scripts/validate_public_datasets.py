"""Verify complete adapted public tables through SDA in an isolated database."""
import argparse
import json
import math
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def validate(source_dir: Path) -> list[dict]:
    from backend import database
    from backend.tools import excel_utils
    from backend.services.file_upload import save_uploaded_file
    from backend.services.evidence_locator import locate_evidence
    from backend.tools.table_tools import aggregate_table

    results = []
    with tempfile.TemporaryDirectory(prefix="sda-public-validation-") as directory:
        excel_utils.DATA_DIR = Path(directory)
        database.DB_PATH = Path(directory) / "app.db"
        database.initialize_database()
        for manifest_path in sorted(source_dir.glob("*/manifest.json")):
            manifest = json.loads(manifest_path.read_text())
            for table in manifest["adapted"]:
                path = manifest_path.parent / table["file"]
                name = f"{manifest_path.parent.name}_{path.name}"
                uploaded = save_uploaded_file(name, path.read_bytes(), "text/csv")
                if not uploaded["ok"]:
                    raise RuntimeError(uploaded)
                file_id = uploaded["data"]["file_id"]
                checks = json.loads(path.with_suffix(".answers.json").read_text())
                for check in checks:
                    result = aggregate_table(file_id, "CSV", check["operation"],
                                             field=check.get("field"), group_by=check.get("group_by"))
                    if not result["ok"]:
                        raise RuntimeError(result)
                    rows = result["data"]["results"]
                    actual = ({row[check["group_by"]]: row["value"] for row in rows}
                              if check.get("group_by") else rows[0]["value"])
                    expected = check["expected"]
                    passed = (actual == expected if isinstance(expected, dict) else
                              math.isclose(actual, expected, rel_tol=1e-6, abs_tol=1e-6))
                    if not passed:
                        raise AssertionError((name, check, actual))
                    evidence = result.get("evidence_chain") or []
                    located = bool(evidence and locate_evidence(evidence[0]["evidence_id"])["ok"])
                    if not located:
                        raise AssertionError(f"聚合来源不可定位：{name}")
                    results.append(dict(file=name, operation=check["operation"], field=check.get("field"),
                                        group_by=check.get("group_by"), actual=actual, passed=True, evidence_locatable=located))
    if not results:
        raise ValueError("未发现已下载并适配的完整数据集")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "data" / "public_datasets")
    parser.add_argument("--output", type=Path, default=Path("/tmp/sda-public-validation.json"))
    args = parser.parse_args()
    results = validate(args.input)
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(results, ensure_ascii=False, indent=2))
