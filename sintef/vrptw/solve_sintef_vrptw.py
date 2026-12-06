#!/usr/bin/env python3
"""解压 SINTEF VRPTW 算例包，按 10 个随机种子分别调用 yunpyopt 求解，
把样本写入 LIST 表、把按实例汇总的结果写入 SUMMARY 表。

用法::

    # 只查看会跑哪些 (算例, 种子) 任务，不求解
    python sintef/vrptw/solve_sintef_vrptw.py --dry-run

    # 手动选择算例执行：精确名，或前缀（c1_ 选中所有 c1_* 算例）
    python sintef/vrptw/solve_sintef_vrptw.py \\
        --yun-version v0.5.0 --only c1_2_1 c1_2_2
    python sintef/vrptw/solve_sintef_vrptw.py \\
        --yun-version v0.5.0 --only c1_

    # 全量：60 个算例 × 种子 37..46，共 600 个样本
    python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --jobs 4

    # 中断后续跑：只补 LIST 中缺的 (算例, 种子, 版本)
    python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --skip-filled

默认种子为 37..46（含端点），每个算例跑 10 次。每个任务使用独立案例目录
副本 ``<work-dir>/runs/<instance>__s<seed>/``：先复制基础目录
``<work-dir>/<instance>/``，再把副本 ``Parameter.yaml`` 的 ``global_seed``
改成当前种子，求解并读完 ``PlanSummary.json`` 后删除副本。因此不同种子可以
并行，基础目录只解压一次且始终保持 ``global_seed: 37``。

默认不覆盖 ``Strategy.lua``，直接使用压缩包内自带的统一策略；只有显式传
``--strategy-lua`` 时才在解压后覆盖。

表约定：
- BKS 表只读，脚本不会写入；
- LIST 表按 ``(Instance, YunSeed, YunVersion)`` upsert，重复行会合并；
- SUMMARY 表按 ``(Instance, YunVersion)`` upsert，只统计当前版本且
  ``YunSeed ∈ 37..46`` 的样本；
- 失败、没有 PlanSummary、或 ``UnassignedCargoOrderCount > 0`` 的样本不写入
  LIST，只记入 ``<work-dir>/solve_manifest.json``，不中断其它任务；批次结束
  时有任何失败/无效样本则退出码为 1。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

BKS_FIELDS = ["Instance", "BksVehicle", "BksDistance"]
LIST_FIELDS = [
    "Instance",
    "BksVehicle",
    "BksDistance",
    "YunVersion",
    "YunSeed",
    "YunVehicle",
    "YunDistance",
    "GapVehicle",
    "GapDistance",
    "RunTime(s)",
]
SUMMARY_FIELDS = [
    "Instance",
    "BksVehicle",
    "BksDistance",
    "YunVersion",
    "YunBksSeed",
    "YunBksVehicle",
    "YunBksDistance",
    "BksGapVehicle",
    "BksGapDistance",
    "SampleSize",
    "BksVehicleYieldRate",
    "AvgGapDistance",
    "AvgRunTime(s)",
]

# 稳定性测试固定使用 37..46 共 10 个种子。
SEEDS = tuple(range(37, 47))
SEED_SET = set(SEEDS)

# PlanSummary.TotalTravelDistance 的单位是米；SINTEF 的距离单位是 1000 米。
METERS_PER_DISTANCE_UNIT = 1000.0

# 解压后必须存在的文件，用来判断算例目录是否完整。
CASE_FILES = (
    "Parameter.yaml",
    "Strategy.lua",
    "Location.csv",
    "CargoOrder.csv",
    "Vehicle.csv",
    "DistMatrix.csv",
)

STRATEGY_FILE = "Strategy.lua"
JUNK_SUFFIXES = (".DS_Store",)

# 只匹配 Parameter.yaml 里 global_seed 所在的整行，保留缩进和行尾注释。
SEED_PATTERN = re.compile(r"(?m)^(\s*global_seed\s*:\s*)(\d+)(\s*(?:#.*)?)$")


def log(message: str) -> None:
    print(message, flush=True)


def to_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def to_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def round_half_up(value: float) -> int:
    """按常规四舍五入取整（Python 内置 round 是 banker's rounding）。"""
    if value >= 0:
        return int(value + 0.5)
    return -int(-value + 0.5)


def is_junk(member: str) -> bool:
    parts = member.split("/")
    name = parts[-1]
    return (
        "__MACOSX" in parts
        or name == ""
        or name.startswith("._")
        or name in JUNK_SUFFIXES
        or not member
    )


def case_ready(case_dir: Path) -> bool:
    if not all((case_dir / name).is_file() for name in CASE_FILES):
        return False
    try:
        text = (case_dir / "Parameter.yaml").read_text(encoding="utf-8")
    except OSError:
        return False
    # 旧版解压目录可能没有 global_seed；这种目录不能复用，必须重新解压。
    return len(SEED_PATTERN.findall(text)) == 1


def extract_cases(zip_dir: Path, work_dir: Path, names: list[str], force: bool) -> dict[str, Path]:
    """把 ``names`` 对应的 zip 解压到 ``work_dir``，返回算例基础目录映射。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    case_dirs: dict[str, Path] = {}
    for name in names:
        archive = zip_dir / f"{name}.zip"
        if not archive.is_file():
            raise FileNotFoundError(f"缺少算例包：{archive}")
        target = work_dir / name
        if force and target.exists():
            shutil.rmtree(target)
        if case_ready(target):
            case_dirs[name] = target
            continue
        if target.exists():
            shutil.rmtree(target)
        with zipfile.ZipFile(archive) as handle:
            members = []
            for info in handle.infolist():
                member = info.filename
                if is_junk(member):
                    continue
                resolved = (work_dir / member).resolve()
                if work_dir.resolve() not in resolved.parents and resolved != work_dir.resolve():
                    raise ValueError(f"{archive} 含越界路径：{member}")
                members.append(info)
            handle.extractall(work_dir, members=members)
        if not case_ready(target):
            raise ValueError(
                f"{archive} 解压后缺少必需文件，或 Parameter.yaml 中找不到唯一的 global_seed：{target}"
            )
        case_dirs[name] = target
    return case_dirs


def apply_strategy(case_dir: Path, strategy_path: Path) -> bool:
    """用统一的策略脚本覆盖算例目录里的 ``Strategy.lua``。

    返回内容是否发生变化，便于汇总日志。始终覆盖（而不是只在缺失时写入），
    保证即使算例目录已经解压过，也会用当前版本的策略重新求解。
    """
    content = strategy_path.read_bytes()
    target = case_dir / STRATEGY_FILE
    if target.is_file() and target.read_bytes() == content:
        return False
    target.write_bytes(content)
    return True


def set_seed(parameter_path: Path, seed: int) -> None:
    """把 ``Parameter.yaml`` 中唯一一处 ``global_seed`` 改成 ``seed``。"""
    text = parameter_path.read_text(encoding="utf-8")
    new_text, count = SEED_PATTERN.subn(lambda match: f"{match.group(1)}{seed}{match.group(3)}", text)
    if count != 1:
        raise ValueError(
            f"{parameter_path} 中 global_seed 出现 {count} 次，期望恰好 1 次；"
            "若基础目录是旧版解压结果，请加 --reextract"
        )
    parameter_path.write_text(new_text, encoding="utf-8")


def prepare_run_dir(base_dir: Path, run_dir: Path) -> None:
    """为单个 (算例, 种子) 任务准备独立的案例目录副本。"""
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    # output/ 是上一次求解的产物，不应带进副本。
    shutil.copytree(base_dir, run_dir, ignore=shutil.ignore_patterns("output"))


def solve_task(task: dict[str, Any]) -> dict[str, Any]:
    """在子进程中求解一个 (算例, 种子) 任务。"""
    name = task["instance"]
    seed = task["seed"]
    base_dir = Path(task["base_dir"])
    run_dir = Path(task["run_dir"])
    started = time.time()
    try:
        prepare_run_dir(base_dir, run_dir)
        set_seed(run_dir / "Parameter.yaml", seed)

        from yunpyopt import solve

        result = solve(str(run_dir), log_level=task["log_level"])
        elapsed = round(time.time() - started, 1)
        summary_path = result.get("plan_summary")
        if not summary_path:
            return {
                "instance": name,
                "seed": seed,
                "error": "precheck 拦截，未生成 PlanSummary",
                "infeasible": result.get("infeasible"),
                "elapsed_second": elapsed,
            }

        summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
        return {
            "instance": name,
            "seed": seed,
            "vehicles": int(summary["TotalLoadCount"]),
            "distance": summary["TotalTravelDistance"] / METERS_PER_DISTANCE_UNIT,
            "unassigned": int(summary.get("UnassignedCargoOrderCount", 0)),
            "total_orders": int(summary.get("TotalCargoOrderCount", 0)),
            "running_second": summary.get("RunningTimeSecond"),
            "elapsed_second": elapsed,
        }
    except Exception as exc:  # 单个任务失败不中断整批
        return {
            "instance": name,
            "seed": seed,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_second": round(time.time() - started, 1),
        }
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def read_table(path: Path, fields: list[str], *, must_exist: bool) -> list[dict[str, str]]:
    """读取并校验表头；空文件视为空表，缺失表按 ``must_exist`` 处理。"""
    if not path.exists():
        if must_exist:
            raise FileNotFoundError(f"缺少表：{path}")
        return []
    if path.stat().st_size == 0:
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        header = [field.strip() for field in (reader.fieldnames or [])]
        if header != fields:
            raise ValueError(f"{path} 表头不符合约定：{reader.fieldnames}；期望：{fields}")
        return [{field: (row.get(field) or "") for field in fields} for row in reader]


def write_table(path: Path, fields: list[str], rows: list[dict[str, str]]) -> None:
    """原子重写整张表，避免中断时留下半张表。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp_path, path)


def load_bks(path: Path) -> tuple[list[dict[str, str]], dict[str, dict[str, str]]]:
    rows = read_table(path, BKS_FIELDS, must_exist=True)
    if not rows:
        raise ValueError(f"{path} 没有数据行")
    by_name: dict[str, dict[str, str]] = {}
    for row in rows:
        name = row["Instance"].strip()
        if not name:
            raise ValueError(f"{path} 存在空 Instance")
        if name in by_name:
            raise ValueError(f"{path} 中 Instance 重复：{name}")
        if to_int(row["BksVehicle"]) is None or to_float(row["BksDistance"]) is None:
            raise ValueError(f"{path} 中 {name} 的 BksVehicle/BksDistance 不是数字")
        row["Instance"] = name
        by_name[name] = row
    return rows, by_name


def normalize_version(value: str) -> str:
    value = value.strip()
    if not value or value.lower() in {"unknown", "none", "n/a"}:
        return "unknown"
    return value if value.lower().startswith("v") else f"v{value}"


def default_version() -> str:
    try:
        import yunpyopt
    except Exception:
        return "unknown"
    return normalize_version(str(getattr(yunpyopt, "__version__", "unknown")))


def upsert(
    rows: list[dict[str, str]],
    new_row: dict[str, str],
    key_fields: tuple[str, ...],
) -> list[dict[str, str]]:
    """按联合键替换旧行（重复键一次全部替换），没有旧行则追加。"""
    kept = [row for row in rows if any(row[field] != new_row[field] for field in key_fields)]
    kept.append(new_row)
    return kept


def sort_list_rows(rows: list[dict[str, str]], order: dict[str, int]) -> list[dict[str, str]]:
    def key(row: dict[str, str]) -> tuple[int, int, str]:
        seed = to_int(row["YunSeed"])
        return (
            order.get(row["Instance"], len(order)),
            seed if seed is not None else 10**9,
            row["YunVersion"],
        )

    return sorted(rows, key=key)


def sort_summary_rows(rows: list[dict[str, str]], order: dict[str, int]) -> list[dict[str, str]]:
    return sorted(rows, key=lambda row: (order.get(row["Instance"], len(order)), row["YunVersion"]))


def make_list_row(
    bks_row: dict[str, str],
    version: str,
    seed: int,
    result: dict[str, Any],
) -> dict[str, str]:
    """把单个有效样本写成 LIST 行。"""
    yun_vehicle = int(result["vehicles"])
    yun_distance = float(result["distance"])
    bks_vehicle = int(bks_row["BksVehicle"])
    bks_distance = float(bks_row["BksDistance"])
    gap_vehicle = yun_vehicle - bks_vehicle

    running = to_float(result.get("running_second"))
    running_text = "" if running is None else str(round_half_up(running))

    return {
        "Instance": bks_row["Instance"],
        "BksVehicle": bks_row["BksVehicle"],
        "BksDistance": bks_row["BksDistance"],
        "YunVersion": version,
        "YunSeed": str(seed),
        "YunVehicle": str(yun_vehicle),
        "YunDistance": f"{yun_distance:.2f}",
        "GapVehicle": str(gap_vehicle),
        # 车辆数比 BKS 多时不统计距离 gap；距离 gap 为相对 BKS 的比例。
        "GapDistance": (
            "" if gap_vehicle > 0 else f"{(yun_distance - bks_distance) / bks_distance:.3f}"
        ),
        "RunTime(s)": running_text,
    }


def make_summary_row(
    bks_row: dict[str, str],
    version: str,
    list_rows: list[dict[str, str]],
) -> dict[str, str] | None:
    """按当前版本 + 种子 37..46 汇总一个实例；没有样本时返回 None。"""
    name = bks_row["Instance"]
    samples: list[dict[str, str]] = []
    for row in list_rows:
        if row["Instance"] != name or row["YunVersion"] != version:
            continue
        if to_int(row["YunSeed"]) not in SEED_SET:
            continue
        if to_int(row["YunVehicle"]) is None or to_float(row["YunDistance"]) is None:
            continue
        samples.append(row)

    if not samples:
        return None

    # 先比车辆数，再比距离，最后用种子保证结果稳定。
    best = min(
        samples,
        key=lambda row: (
            int(row["YunVehicle"]),
            float(row["YunDistance"]),
            int(row["YunSeed"]),
        ),
    )
    bks_vehicle = int(bks_row["BksVehicle"])
    bks_distance = float(bks_row["BksDistance"])
    best_vehicle = int(best["YunVehicle"])
    best_distance = float(best["YunDistance"])
    gap_vehicle = best_vehicle - bks_vehicle
    # BksGapDistance 取 yun Bks 样本的 GapDistance（相对 BKS 的比例）。
    gap_distance = (
        "" if gap_vehicle > 0 else f"{(best_distance - bks_distance) / bks_distance:.3f}"
    )

    gap_zero_samples = [row for row in samples if to_int(row["GapVehicle"]) == 0]
    gap_zero_gaps = [
        float(row["GapDistance"])
        for row in gap_zero_samples
        if row.get("GapDistance") not in (None, "")
    ]
    runtimes = [to_float(row["RunTime(s)"]) for row in samples]
    runtimes = [value for value in runtimes if value is not None]

    return {
        "Instance": name,
        "BksVehicle": bks_row["BksVehicle"],
        "BksDistance": bks_row["BksDistance"],
        "YunVersion": version,
        "YunBksSeed": best["YunSeed"],
        "YunBksVehicle": best["YunVehicle"],
        "YunBksDistance": best["YunDistance"],
        "BksGapVehicle": str(gap_vehicle),
        "BksGapDistance": gap_distance,
        "SampleSize": str(len(samples)),
        "BksVehicleYieldRate": f"{len(gap_zero_samples) / len(samples):.2f}",
        "AvgGapDistance": (
            f"{sum(gap_zero_gaps) / len(gap_zero_gaps):.3f}" if gap_zero_gaps else ""
        ),
        "AvgRunTime(s)": str(round_half_up(sum(runtimes) / len(runtimes))) if runtimes else "",
    }


def format_duration(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m{rest:02d}s"


def write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def main(argv: list[str] | None = None) -> int:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zip-dir", type=Path, default=script_dir / "200customers", help="算例 zip 所在目录")
    parser.add_argument(
        "--bks-csv",
        type=Path,
        default=script_dir.parent / "SINTER_VRPTW_INSTANCE_BKS.csv",
        help="BKS 表（只读）",
    )
    parser.add_argument(
        "--list-csv",
        type=Path,
        default=script_dir.parent / "SINTER_VRPTW_INSTANCE_LIST.csv",
        help="样本明细表（写入）",
    )
    parser.add_argument(
        "--summary-csv",
        type=Path,
        default=script_dir.parent / "SINTER_VRPTW_INSTANCE_SUMMARY.csv",
        help="按实例汇总表（写入）",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "yun_sintef_vrptw" / "200customers",
        help="解压基础目录与临时求解目录",
    )
    parser.add_argument(
        "--yun-version",
        default=None,
        help="写入 YunVersion 的版本号，例如 v0.5.0；默认取 yunpyopt.__version__",
    )
    parser.add_argument("--jobs", type=int, default=4, help="并行任务数（一个任务 = 一个算例 × 一个种子）")
    parser.add_argument(
        "--only",
        nargs="+",
        metavar="INSTANCE",
        help=(
            "只求解指定算例；支持精确名或前缀（如 c1_ 选中所有 c1_ 开头的算例），"
            "精确名优先，默认 BKS 表中的全部算例"
        ),
    )
    parser.add_argument(
        "--skip-filled",
        action="store_true",
        help="跳过 LIST 中已存在的 (算例, 种子, 版本)，用于中断续跑",
    )
    parser.add_argument("--reextract", action="store_true", help="重新解压算例基础目录")
    parser.add_argument("--dry-run", action="store_true", help="只打印 (算例, 种子) 任务清单，不求解")
    parser.add_argument("--log-level", default="warn", help="求解器日志级别")
    parser.add_argument(
        "--strategy-lua",
        type=Path,
        default=None,
        help="统一策略脚本；指定后解压时覆盖每个算例的 Strategy.lua，不指定则使用压缩包自带的策略",
    )
    parser.add_argument(
        "--no-strategy-override",
        action="store_true",
        help="不覆盖算例自带的 Strategy.lua，改用压缩包里的策略",
    )
    args = parser.parse_args(argv)

    if args.jobs < 1:
        parser.error("--jobs 必须大于等于 1")
    if (
        args.strategy_lua is not None
        and not args.no_strategy_override
        and not args.dry_run
        and not args.strategy_lua.is_file()
    ):
        parser.error(f"统一策略脚本不存在：{args.strategy_lua}")

    try:
        bks_rows, bks_by_name = load_bks(args.bks_csv)
        list_rows = read_table(args.list_csv, LIST_FIELDS, must_exist=False)
        summary_rows = read_table(args.summary_csv, SUMMARY_FIELDS, must_exist=False)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    if args.yun_version:
        version = normalize_version(args.yun_version)
    else:
        version = default_version()
        log(
            f"未指定 --yun-version，使用 yunpyopt.__version__ = {version}；"
            "如果本机 metadata 过期，请显式传 --yun-version。"
        )

    bks_order = {row["Instance"]: index for index, row in enumerate(bks_rows)}
    names = [row["Instance"] for row in bks_rows]
    if args.only:
        selected = set()
        unmatched = []
        for token in args.only:
            if not token:
                parser.error("--only 的算例名/前缀不能为空")
            if token in bks_by_name:
                selected.add(token)
                continue
            matches = [name for name in names if name.startswith(token)]
            if not matches:
                unmatched.append(token)
            selected.update(matches)
        if unmatched:
            parser.error(
                "BKS 表中没有这些算例或前缀：" + ", ".join(unmatched)
            )
        names = [name for name in names if name in selected]
    if not names:
        log("没有需要求解的算例。")
        return 0

    existing = {
        (row["Instance"], row["YunVersion"], to_int(row["YunSeed"])) for row in list_rows
    }
    planned: list[tuple[str, int]] = []
    skipped = 0
    for name in names:
        for seed in SEEDS:
            if args.skip_filled and (name, version, seed) in existing:
                skipped += 1
                continue
            planned.append((name, seed))

    if args.dry_run:
        log(
            f"版本：{version}；种子：{SEEDS[0]}..{SEEDS[-1]}；"
            f"算例：{len(names)}；任务：{len(planned)}；已存在跳过：{skipped}"
        )
        for name in names:
            seeds = [seed for candidate, seed in planned if candidate == name]
            log(f"  {name}: {','.join(str(seed) for seed in seeds) if seeds else '(已全部存在，跳过)'}")
        return 0

    if not planned:
        log("没有需要求解的任务。")
        return 0

    active_names = sorted({name for name, _ in planned}, key=lambda name: bks_order[name])

    log(f"算例目录：{args.zip_dir}")
    log(f"工作目录：{args.work_dir}")
    log(f"BKS 表（只读）：{args.bks_csv}")
    log(f"样本表：{args.list_csv}")
    log(f"汇总表：{args.summary_csv}")
    log(
        f"版本：{version}；种子：{SEEDS[0]}..{SEEDS[-1]}；"
        f"任务：{len(planned)} 个；并行度：{args.jobs}"
    )

    case_dirs = extract_cases(args.zip_dir, args.work_dir, active_names, force=args.reextract)

    if args.no_strategy_override or args.strategy_lua is None:
        log("策略覆盖：未指定外部策略，使用压缩包自带的 Strategy.lua")
    else:
        changed = sum(apply_strategy(case_dirs[name], args.strategy_lua) for name in active_names)
        log(
            f"策略覆盖：{args.strategy_lua} → {len(active_names)} 个算例的 "
            f"Strategy.lua（{changed} 个内容有变化）"
        )

    run_root = args.work_dir / "runs"
    run_root.mkdir(parents=True, exist_ok=True)
    tasks = [
        {
            "instance": name,
            "seed": seed,
            "base_dir": str(case_dirs[name]),
            "run_dir": str(run_root / f"{name}__s{seed}"),
            "log_level": args.log_level,
        }
        for name, seed in planned
    ]

    started = time.time()
    completed: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    manifest_path = args.work_dir / "solve_manifest.json"

    def manifest_payload() -> dict[str, Any]:
        return {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "zip_dir": str(args.zip_dir),
            "bks_csv": str(args.bks_csv),
            "list_csv": str(args.list_csv),
            "summary_csv": str(args.summary_csv),
            "yun_version": version,
            "seeds": list(SEEDS),
            "jobs": args.jobs,
            "strategy_lua": None
            if (args.no_strategy_override or args.strategy_lua is None)
            else str(args.strategy_lua),
            "planned_tasks": len(planned),
            "completed": completed,
            "failures": failures,
            "invalid_samples": invalid,
        }

    write_manifest(manifest_path, manifest_payload())

    done = 0
    total = len(planned)
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(solve_task, task): task for task in tasks}
        for future in as_completed(futures):
            task = futures[future]
            name = task["instance"]
            seed = task["seed"]
            try:
                result = future.result()
            except Exception as exc:  # 子进程崩溃等
                result = {
                    "instance": name,
                    "seed": seed,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            done += 1
            elapsed = time.time() - started
            eta = elapsed / done * (total - done) if done else 0.0
            eta_text = format_duration(eta)

            if "error" in result:
                failures.append(result)
                log(f"[{done}/{total}] {name} seed={seed} 失败：{result['error']}（eta {eta_text}）")
            elif result.get("unassigned", 0) > 0:
                invalid.append(result)
                log(
                    f"[{done}/{total}] {name} seed={seed} 未分配 "
                    f"{result['unassigned']}/{result['total_orders']} 单，样本丢弃（eta {eta_text}）"
                )
            else:
                list_row = make_list_row(bks_by_name[name], version, seed, result)
                list_rows = upsert(
                    list_rows, list_row, ("Instance", "YunVersion", "YunSeed")
                )
                list_rows = sort_list_rows(list_rows, bks_order)
                write_table(args.list_csv, LIST_FIELDS, list_rows)

                summary_row = make_summary_row(bks_by_name[name], version, list_rows)
                if summary_row is None:
                    summary_rows = [
                        row
                        for row in summary_rows
                        if not (row["Instance"] == name and row["YunVersion"] == version)
                    ]
                else:
                    summary_rows = upsert(
                        summary_rows, summary_row, ("Instance", "YunVersion")
                    )
                summary_rows = sort_summary_rows(summary_rows, bks_order)
                write_table(args.summary_csv, SUMMARY_FIELDS, summary_rows)

                completed.append(result)
                log(
                    f"[{done}/{total}] {name} seed={seed}: 车辆 {list_row['YunVehicle']}"
                    f"（BKS {list_row['BksVehicle']}，gap {list_row['GapVehicle']}），"
                    f"距离 {list_row['YunDistance']}（BKS {list_row['BksDistance']}，"
                    f"gap {list_row['GapDistance'] or '-'}），"
                    f"RunTime {list_row['RunTime(s)'] or '-'}s（eta {eta_text}）"
                )

            write_manifest(manifest_path, manifest_payload())

    write_manifest(manifest_path, manifest_payload())
    log(
        f"完成 {len(completed)}/{total} 个样本，失败 {len(failures)}，"
        f"未分配丢弃 {len(invalid)}，总耗时 {format_duration(time.time() - started)}"
    )
    log(f"样本表：{args.list_csv}")
    log(f"汇总表：{args.summary_csv}")
    log(f"求解清单：{manifest_path}")

    if failures or invalid:
        if failures:
            log("失败清单：")
            for item in failures:
                log(f"  - {item['instance']} seed={item['seed']}: {item['error']}")
        if invalid:
            log("未分配样本：")
            for item in invalid:
                log(
                    f"  - {item['instance']} seed={item['seed']}: 未分配 "
                    f"{item['unassigned']}/{item['total_orders']}"
                )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
