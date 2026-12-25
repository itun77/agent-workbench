import hashlib
import json
import subprocess
from pathlib import Path

from . import context
from .config import checked_path, matches
from .models import Blocked, Reason as R
from .runners import coverage, encode_prompt, verdict


def current_review_scope(engine):
    return {
        "allowed_files": list(engine.specs[engine.key]["allowed_files"]),
        "scope_extra": list(engine.task["scope_extra"]),
    }


def verify_review_patch(engine, event):
    try:
        patch = checked_path(engine.folder, Path(event["output"]).with_suffix(".patch").as_posix())
        if hashlib.sha256(patch.read_bytes()).hexdigest() != event.get("patch_sha256"):
            raise ValueError("补丁校验失败")
        if "packet" in event:
            packet = checked_path(engine.folder, event["packet"])
            if hashlib.sha256(packet.read_bytes()).hexdigest() != event.get("packet_sha256"):
                raise ValueError("人工交接包校验失败")
    except (OSError, ValueError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"按需补丁或交接包不可用：{exc}") from exc


def review_base(engine):
    t = engine.task
    latest_reject = None
    for ev in reversed(t["history"]):
        if ev.get("step") == "ROLLBACK":
            break
        if ev.get("step") == "REVIEW" and ev.get("verdict") == "REJECT":
            latest_reject = ev
            break
    if latest_reject is None or latest_reject.get("coverage") != "FULL":
        return None
    base_tree = latest_reject.get("tree")
    base_seq = latest_reject.get("seq")
    if (latest_reject.get("result") != "OK" or latest_reject.get("exit_code") not in (None, 0)
            or not base_tree or type(base_seq) is not int
            or t.get("last_rejected_tree") != base_tree
            or t.get("last_rejected_seq") != base_seq):
        raise Blocked(R.REVIEW_BLOCKED, "已记录完整驳回的历史事件、序号或快照不匹配")
    if not engine.snap.tree_exists(base_tree):
        raise Blocked(R.REVIEW_BLOCKED, f"已记录完整驳回的快照缺失或损坏：{base_tree}")
    output_rel = latest_reject.get("output")
    expected_sha = latest_reject.get("output_sha256")
    if output_rel != f"{engine.key}/{base_seq:02d}_review.md" or not expected_sha:
        raise Blocked(R.REVIEW_BLOCKED, "已记录完整驳回缺少回执路径或校验摘要")
    try:
        raw_receipt = checked_path(engine.folder, output_rel).read_bytes()
    except (OSError, ValueError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"已记录完整驳回的回执缺失或不可读：{output_rel}") from exc
    if hashlib.sha256(raw_receipt).hexdigest() != expected_sha:
        raise Blocked(R.REVIEW_BLOCKED, f"已记录完整驳回的回执校验摘要不符：{output_rel}")
    if latest_reject.get("delivery_mode") == "on_demand":
        verify_review_patch(engine, latest_reject)
    receipt_text = raw_receipt.decode("utf-8", errors="replace")
    rec_decision, _ = verdict(receipt_text)
    if rec_decision != "REJECT" or coverage(receipt_text) != "full":
        raise Blocked(R.REVIEW_BLOCKED, f"已记录完整驳回的回执内容与记录不符：{output_rel}")
    # 以下属于正常不具备增量资格的情形，在任务起点与基准均完好时安全回退全量。
    if latest_reject.get("review_scope") != current_review_scope(engine):
        return None
    return base_tree, base_seq, receipt_text


def prepare_incremental_review(engine, tree, full_body, full_stats, base):
    t = engine.task
    if base is None:
        return None
    base_tree, base_seq, receipt_text = base
    if t.get("force_full_review_tree") == tree:
        return None
    try:
        delta_changes = engine.snap.changes(base_tree, tree)
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"无法生成本轮增量清单：{exc}") from exc
    if not delta_changes:
        return None
    try:
        delta_body, delta_stats = engine.snap.patch(base_tree, tree, engine.cfg["generated_files"])
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"无法生成本轮增量差异：{exc}") from exc
    if len(delta_body) + len(delta_stats) >= len(full_body) + len(full_stats):
        return None
    try:
        # 调度已从任务起点检查范围，复用同一份累计差异。
        cum_changes = engine.snap.changes(t["tree_pre"], tree)
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"无法生成累计审查资料：{exc}") from exc
    gen_paths = [p for p in sorted(cum_changes)
                 if any(matches(pattern, p) for pattern in engine.cfg["generated_files"])]
    return {
        "task_start_tree": t["tree_pre"],
        "base_tree": base_tree,
        "base_seq": base_seq,
        "tested_tree": tree,
        "cumulative_changes": cum_changes,
        "generated_paths": gen_paths,
        "base_receipt": receipt_text,
        "delta_body": delta_body,
        "delta_stats": delta_stats,
        "cum_body": full_body,
        "cum_stats": full_stats,
    }


def build_agy_incremental_materials(inc):
    changes_bytes = (
        "\n".join(f"{flag}\t{path}" for path, flag in sorted(inc["cumulative_changes"].items())) + "\n"
        if inc["cumulative_changes"] else "(无)\n"
    ).encode("utf-8")
    entries = [
        ("cumulative_changes.txt", "任务起点至当前候选的全任务累计变更清单", changes_bytes),
        ("cumulative_diff.patch", "受授权范围约束的非生成文件累计差异（禁外部 diff/textconv）", inc["cum_body"]),
        ("cumulative_generated.stat", "受授权范围约束的生成文件累计变更统计（仅 stat）", inc["cum_stats"]),
    ]
    manifest_files = [
        {
            "name": name,
            "purpose": purpose,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        for name, purpose, data in entries
    ]
    manifest = {
        "mode": "incremental",
        "task_start_tree": inc["task_start_tree"],
        "base_tree": inc["base_tree"],
        "base_review_seq": inc["base_seq"],
        "tested_tree": inc["tested_tree"],
        "files": manifest_files,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    materials = {"manifest.json": manifest_bytes}
    for name, _, data in entries:
        materials[name] = data
    prompt_files = [
        {"name": "manifest.json", "purpose": "增量补查资料清单与摘要"},
        *[{"name": item["name"], "purpose": item["purpose"]} for item in manifest_files],
    ]
    return materials, prompt_files


def fold_review(engine, before, after, template, rules, name, backend, limit, body, stats, workdir,
                size=None, incremental=None, allow_missing_review=False):
    """审查超限时按单文件差异从大到小自动折叠结构化数据文件，并复验正文与提示词上限。"""
    diff_limit = engine.cfg["diff_max_bytes"]
    # 增量必须交付完整本轮差异，累计补查无法还原本轮撤销的改动。
    candidates = [] if incremental else engine.snap.fold_candidates(before, after, engine.cfg["generated_files"])
    folded = []
    count = 0
    folded_text = ""
    folded_meta = []
    total_diff = len(body)
    # 按当前超出量批量选取足够多的最大候选文件，避免逐文件重复执行 git diff。
    while count < len(candidates):
        need = max(0, total_diff - diff_limit)
        if limit is not None and size is not None:
            need = max(need, size - limit)
        shed = 0
        while count < len(candidates) and (shed == 0 or shed < need):
            item = candidates[count]
            folded.append(item)
            shed += item[2]
            count += 1
        body, stats, folded_stat, folded_meta = engine.snap.patch_with_folded(
            before, after, engine.cfg["generated_files"], folded)
        folded_text = context.format_folded(folded_stat, folded_meta)
        # 折叠摘要（含标题、换行与 generated_files 统计段）计入 diff 预算，与落盘补丁保持同一字节口径。
        total_diff = len(context.serialize_folded_patch(body, stats, folded_text))
        if total_diff > diff_limit:
            size = None
            continue
        prompt, digest = context.build(engine.root, engine.folder, "review", template, engine.s,
                                       engine.specs[engine.key], engine._commands(), body, stats,
                                       rules, folded=folded_text, incremental=incremental,
                                       allow_missing_review=allow_missing_review)
        size = len(encode_prompt(prompt, backend))
        if limit is None or size <= limit:
            return body, stats, folded_text, folded_meta, prompt, digest, None
    try:
        segments = engine.snap._review_segments(before, after, engine.cfg["generated_files"],
                                                {item[0] for item in folded})
        if segments:
            rows, patch = segments
            scope = "本轮增量" if incremental else "全量累计"
            if backend.get("protocol") == "agy":
                filename = "round_diff.patch" if incremental else "cumulative_diff.patch"
                if incremental:
                    directory = incremental["material_dir"]
                    with (workdir / directory / filename).open("xb") as stream:
                        stream.write(patch)
                else:
                    directory = engine.snap.write_review_materials(workdir, {filename: patch})
                if (workdir / directory / filename).read_bytes() != patch:
                    raise ValueError("按需资料校验失败")
                source = f"{scope}只读资料 {directory}/{filename}（行号从 1 开始，含首尾）"
                if incremental:
                    source += f"；累计补查 {directory}/cumulative_diff.patch"
            else:
                source = ("只读 Git，逐文件按字面量引用路径和单个状态，分段读至末尾（清单行号为拼接补丁行号）：\n"
                          "git --no-optional-locks --literal-pathspecs diff --no-ext-diff --no-textconv "
                          f"--no-renames --diff-filter=<status> {before} {after} -- <path>")
            manifest = "\n".join([f"按需审查：{scope}必审清单 {before} → {after}", source,
                                  "逐项读完全部行段，禁止仅凭清单通过。版本不符、资料损坏或不可用必须 BLOCKED。"
                                  "通过必须声明 COVERAGE: FULL。", *rows]).encode("utf-8")
            diff_bytes = len(context.serialize_folded_patch(manifest, stats, folded_text))
            prompt, digest = context.build(engine.root, engine.folder, "review", template, engine.s,
                                           engine.specs[engine.key], engine._commands(), manifest, stats,
                                           rules, folded=folded_text, incremental=incremental,
                                           allow_missing_review=allow_missing_review)
            sent = len(encode_prompt(prompt, backend))
            if diff_bytes > diff_limit or (limit is not None and sent > limit):
                raise Blocked(R.DIFF_LARGE, f"按需清单差异 {diff_bytes}/{diff_limit} 字节，提示词 {sent}/{limit} 字节")
            return patch, stats, folded_text, folded_meta, prompt, digest, diff_bytes
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise Blocked(R.REVIEW_BLOCKED, f"按需资料不可用：{exc}") from exc
    if total_diff > diff_limit:
        raise Blocked(R.DIFF_LARGE, f"审查正文 {total_diff} 字节")
    raise Blocked(R.DIFF_LARGE,
                  f"审查提示词 {size} 字节超过 {name} 上限 {limit} 字节（差异 {len(body)} 字节）")
