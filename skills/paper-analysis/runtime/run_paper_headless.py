"""从已准备的 Reset 运行目录启动 DSH，并记录正式交付状态。"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

RUNTIME_FILES = ("record.cjs", "paper_reset_mcp.py", "paper_mcp.py", "reset_result.py",
                 "shared_answer_regions.py")
EVIDENCE_ENV = ("PAPER_ANALYSIS_MINERU_URL", "PAPER_ANALYSIS_YOLO_URL", "PAPER_ANALYSIS_YOLO_WORKERS",
                "PAPER_ANALYSIS_YOLO_TIMEOUT", "PAPER_ANALYSIS_YOLO_META_JSON", "PAPER_MCP_IMAGE_BYTES")
def stage_runtime(run):
    """复制本次运行所需的完整宿主和录制器，隔离工作区临时文件清理。"""
    source = Path(__file__).resolve().parent
    for name in RUNTIME_FILES:
        if not (source / name).is_file():
            raise FileNotFoundError(source / name)
    runtime = run / "runtime"
    runtime.mkdir()
    for name in RUNTIME_FILES:
        shutil.copyfile(source / name, runtime / name)
    return runtime


def completed_delivery(events, output, policy, log):
    """确认真实导出工具调用的回执和两份交付文件。"""
    exports = set()
    for line in events:
        log.write(line)
        log.flush()
        try:
            event = json.loads(line)
        except ValueError:
            continue
        call_id = event.get("callId")
        if event.get("tool") == "mcp__paper__export_final_result" and call_id:
            exports.add(call_id)
        if event.get("type") != "tool_result" or call_id not in exports:
            continue
        exports.remove(call_id)
        if event.get("status") != "completed":
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(event["result"].lstrip())
            if (data.get("status") == "ready" and data.get("delivery_policy") == policy
                    and re.fullmatch("[a-f0-9]{64}", data.get("digest", ""))
                    and all(Path(data[k]).resolve() == output / name and (output / name).is_file()
                            for k, name in (("html", "report.html"), ("json", "result.json")))):
                return data
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return None


def main():
    """配置本轮 MCP 与 HTTP 录制，启动单 Agent 并在交付后退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--delivery-mode", choices=("low", "advanced"), default="advanced")
    parser.add_argument("--no-question-boxes", action="store_true")
    parser.add_argument("--no-material-boxes", action="store_true")
    args = parser.parse_args()
    run = args.run_dir.resolve(strict=True)
    output = run / "delivery"
    output.mkdir(exist_ok=True)
    if any(output.iterdir()) or (run / "run.jsonl").exists():
        parser.error("需要一个新的运行目录")
    env = os.environ.copy()
    shim = shutil.which("dsh.cmd")
    if not shim:
        parser.error("找不到 dsh.cmd")
    cli = Path(shim).parent / "node_modules/@deepseek-ai/dsh/lib/bin.js"
    home = Path(env.get("DSH_HOME", run / "dsh-home")).resolve(strict=True)
    env["DSH_HOME"] = str(home)
    skill = (home / "skills/paper-analysis").resolve(strict=True)
    if not (skill / "tools/paper.py").is_file():
        parser.error("本轮 Skill 缺少 tools/paper.py")
    runtime = stage_runtime(run)
    flags = ["--delivery-mode", args.delivery_mode]
    if args.no_question_boxes:
        flags.append("--no-question-boxes")
    if args.no_material_boxes:
        flags.append("--no-material-boxes")
    policy = {"delivery_mode": args.delivery_mode, "question_boxes": not args.no_question_boxes,
              "material_boxes": not args.no_material_boxes}
    config = {"serverName": "paper", "transport": "stdio", "command": sys.executable,
              "args": ["-B", str(runtime / "paper_reset_mcp.py"), str(skill), str(run), *flags],
              "failOnStartupError": True, "toolCallTimeoutMs": 385_000,
              "env": {name: env[name] for name in EVIDENCE_ENV if name in env}}
    patch = run / "paper-mcp.patch.yml"
    patch.write_text(json.dumps([{"insert": [{"id": "paper-mcp", "name": "@deepseek-ai/dsh-mcp-client",
                                              "config": config}]}], ensure_ascii=False), encoding="utf8")
    prompt = run / "effective-task.txt"
    task = (run / "task.txt").read_text(encoding="utf-8-sig")
    prompt.write_text(f"本次已选定交付参数 {' '.join(flags)}。从开始按这组参数执行，正式导出须使用同样的参数。\n\n{task}", encoding="utf8")
    command = ["node"]
    if env.get("DSH_TRACE_DIR") and env.get("DSH_TRACE_ENDPOINT"):
        # 直接给主 Node 进程传 --require，工具启动的 Node 进程不继承录制器。
        command.extend(["--require", str(runtime / "record.cjs")])
    command.extend([str(cli), "--profile", "headless", "--patch", str(patch), "--permission-mode",
                    "workspace-write", "--approval-policy", "never", "--json", "-"])
    started = time.monotonic()
    with prompt.open("rb") as stdin, (run / "stderr.log").open("xb") as stderr, (run / "run.jsonl").open("x", encoding="utf8") as log:
        worker = subprocess.Popen(command, cwd=run, env=env, stdin=stdin, stderr=stderr, stdout=subprocess.PIPE,
                                  encoding="utf8", errors="replace", creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        try:
            delivery = completed_delivery(worker.stdout, output, policy, log)
        finally:
            if worker.poll() is None:
                try:
                    worker.send_signal(signal.CTRL_BREAK_EVENT)
                    worker.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    worker.kill()
                    worker.wait()
            worker.stdout.close()
    status = {"status": "ready" if delivery else "no_delivery", "elapsed_sec": round(time.monotonic() - started, 1),
              "worker_exit_code": worker.returncode, "delivery_policy": policy, "delivery": delivery}
    (run / "run-status.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf8")
    return 0 if delivery else 1


if __name__ == "__main__":
    raise SystemExit(main())
