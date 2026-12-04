"""Create a coherent fictional campus corpus, optionally import into a new KB.

Default output is examples/student_materials. Existing files are never replaced.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def materials() -> dict[str, str]:
    return {
        "演示_材料说明.md": """# 星河学院学生事务演示材料

全部人物、学号、政策与日期均为合成测试数据，不代表真实学校规定。
适用学期：2026 秋季。统一主键为学号，姓名不能作为唯一关联条件。

材料包括考勤、活动签到、选课、电子档案、申请表、问卷、简历和学校通知。
考勤统计只计状态为“缺勤”的记录；“请假”单列，不计为缺勤。
签到按“学号+活动编号”去重；重复签到不应增加参与人数。
电子档案的获奖信息用于经历查询，不能替代成绩或申请资格依据。
JSONL 每行是一份独立问卷；TSV 与 CSV 复用表格工具，逻辑 Sheet 名为 CSV。

预期：S001 缺勤 1 次、请假 1 次；ACT01 不重复参与学生 2 人；
S001 已选 CS101、MA101，共 6 学分；2026 秋季问卷满意度均值为 4。
""",
        "演示_考勤记录.csv": "学号,姓名,课程编号,日期,状态\nS001,林星,CS101,2026-09-01,出勤\nS001,林星,CS101,2026-09-08,缺勤\nS001,林星,CS101,2026-09-15,请假\nS002,陈月,CS101,2026-09-01,迟到\nS003,林星,MA101,2026-09-01,出勤\n",
        "演示_活动签到.csv": "学号,活动编号,活动名称,签到时间\nS001,ACT01,志愿服务,2026-10-10T09:00:00\nS001,ACT01,志愿服务,2026-10-10T09:01:00\nS002,ACT01,志愿服务,2026-10-10T09:02:00\nS003,ACT02,职业规划,2026-10-11T14:00:00\n",
        "演示_选课记录.tsv": "学号\t课程编号\t课程名称\t学分\t状态\nS001\tCS101\t程序设计\t3\t已选\nS001\tMA101\t高等数学\t3\t已选\nS002\tCS101\t程序设计\t3\t已选\nS002\tMA101\t高等数学\t3\t已退\n",
        "演示_电子档案.xml": """<?xml version="1.0" encoding="UTF-8"?>
<档案库><学生 学号="S001"><姓名>林星</姓名><专业>计算机科学</专业><教育经历><学校>星河学院</学校><入学年份>2024</入学年份></教育经历><获奖经历><奖项>程序设计竞赛校级二等奖</奖项><时间>2026-05-20</时间></获奖经历></学生><学生 学号="S003"><姓名>林星</姓名><专业>数学</专业></学生></档案库>
""",
        "演示_在线申请表.json": json.dumps({"material_type": "实习申请", "semester": "2026秋季", "student_id": "S001", "applicant": "林星", "organization": "虚构星河实验室", "reason": "申请参加教学实习，研究课程助教系统。", "attachments": ["演示_个人简历.md"], "status": "待审核"}, ensure_ascii=False, indent=2) + "\n",
        "演示_调查问卷.jsonl": "\n".join(json.dumps(row, ensure_ascii=False) for row in [
            {"student_id": "S001", "semester": "2026秋季", "satisfaction": 5, "comment": "希望增加实验课"},
            {"student_id": "S002", "semester": "2026秋季", "satisfaction": 3, "comment": "建议延长图书馆开放时间"},
            {"student_id": "S003", "semester": "2026秋季", "satisfaction": 4, "comment": "课程资源较充足"},
        ]) + "\n",
        "演示_个人简历.md": "# 林星个人简历（虚构）\n\n学号：S001；专业：计算机科学；入学年份：2024。\n\n## 项目经历\n2026 年参与课程助教系统，负责表格清洗、接口对接和文档检索。\n\n## 活动经历\n参与 ACT01 志愿服务。联系方式未提供，不能从其他同名学生资料推断。\n",
        "演示_学校通知.txt": "星河学院 2026 秋季选课与实习通知（虚构）\n选课截止日期为 2026-09-20，已退课程不计入在修学分。\n实习申请需提交在线申请表、个人简历和导师意见，截止日期为 2026-10-30。\n本通知仅用于测试材料检索和来源定位，不能作为真实审批依据。\n",
        "演示_考勤处理办法.md": "# 星河学院考勤办法（虚构）\n\n适用学期：2026 秋季。\n\n## 统计口径\n出勤、迟到、缺勤、请假分别统计；请假不计缺勤。\n课程缺勤达到 3 次时触发人工核查，不能直接推断处分。\n\n## 证据要求\n核查需同时提供考勤记录、课程编号及记录日期。缺少记录时说明资料不足。\n",
        "演示_研究报告.md": "# 教学活动观察报告（合成）\n\n## 研究范围\n仅分析 ACT01 与 ACT02 的演示签到。\n\n## 方法\n以学号和活动编号联合去重。ACT01 原始签到三条，其中 S001 重复一次，实际参与两人。\n\n## 局限\n签到只说明登记情况，不能据此推断学习效果或完整出席时长。\n",
    }


def generate(destination: Path) -> list[Path]:
    destination.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, content in materials().items():
        path = destination / name
        if path.exists():
            if path.read_text() != content:
                raise ValueError(f"已有文件内容不同，禁止覆盖：{path}")
        else:
            path.write_text(content, encoding="utf-8")
        paths.append(path)
    return paths


def import_materials(paths: list[Path], name: str) -> dict:
    from backend import database
    from backend.repositories.knowledge_repository import KnowledgeRepository
    from backend.services.file_upload import save_uploaded_file
    from backend.services.file_locator import resolve_by_file_id

    database.initialize_database()
    repository = KnowledgeRepository(database._connect)
    existing = next((row for row in repository.list() if row["name"] == name), None)
    identifier = existing["knowledge_base_id"] if existing else repository.create(
        name, "2026秋季虚构校园材料，包含统一学号、重复签到及同名学生测试。", database.utc_now())
    for path in paths:
        record = database.get_file_record(path.name)
        if record is None:
            result = save_uploaded_file(path.name, path.read_bytes())
            if not result["ok"]:
                raise RuntimeError(result)
            record = database.get_file_record_by_id(result["data"]["file_id"])
        elif resolve_by_file_id(record["file_id"]).read_bytes() != path.read_bytes():
            raise ValueError(f"同名文件内容不同，停止导入：{path.name}")
        if not record["queryable"]:
            raise ValueError(f"文件当前不可查询：{path.name}")
        repository.attach(identifier, record["file_id"], database.utc_now())
    return repository.get(identifier)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "examples" / "student_materials")
    parser.add_argument("--import-kb", metavar="NAME", help="import through canonical upload pipeline")
    args = parser.parse_args()
    paths = generate(args.output)
    print(json.dumps(import_materials(paths, args.import_kb) if args.import_kb else
                     {"files": len(paths), "output": str(args.output)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
