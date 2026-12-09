"""Run three independent seeds against frozen code and one frozen 1C snapshot.

No live OData requests. Failed API startup stops the batch instead of producing
an apparent quality score from infrastructure failures.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def freeze(destination):
    if destination.exists():
        raise ValueError("Каталог исходного кода уже существует; выберите новый --freeze.")
    paths = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT).decode().split("\0")
    destination.mkdir(parents=True)
    for relative in filter(None, paths):
        source = ROOT / relative
        if source.is_file() and not source.is_symlink():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    print("Исходный код зафиксирован:", destination, flush=True)


def run(args):
    if args.freeze:
        freeze(args.freeze.resolve())
        args.source = args.freeze
    source, output = args.source.resolve(), args.out.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Каталог результатов должен быть новым.")
    output.mkdir(parents=True, exist_ok=True)
    original = args.cases.resolve()
    rows = [json.loads(line) for line in original.read_text().splitlines() if line.strip()]
    if args.legacy_schema:
        # Legacy runtime never sees expected answers; remove only fields its input schema cannot parse.
        for row in rows:
            for key in ["chart_type", "verified"]:
                row["expect"].pop(key, None)
    compatible = output / "runtime-cases.jsonl"
    compatible.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    compatible.with_suffix(".meta.json").write_text(original.with_suffix(".meta.json").read_text())
    shutil.copy2(original, output / "canonical-cases.jsonl")
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("ODATA_", "ONEC_"))}
    environment.update({k: v for k, v in dotenv_values(ROOT / ".env").items()
                        if v and k in {"OPENROUTER_API_KEY", "QWEN_MODEL"}})
    if not environment.get("OPENROUTER_API_KEY"):
        raise ValueError("Нужен OPENROUTER_API_KEY в локальном .env.")
    processes = []
    try:
        for seed in args.seeds:
            folder = output / f"seed{seed}"
            log = (output / f"seed{seed}.log").open("w")
            command = [sys.executable, "-m", "agent", "eval", "--backend", "onec-snapshot", "--snapshot",
                       str(args.snapshot.resolve()), "--allow-demo", "--cases", str(compatible), "--out", str(folder), "--seed", str(seed)]
            if not args.legacy_schema:
                command += ["--planner", args.planner]
            process = subprocess.Popen(command, cwd=source, env=environment, stdout=log, stderr=subprocess.STDOUT)
            processes.append((seed, process, log, folder))
            print("Запущен seed", seed, flush=True)
            # Validate the first actual request before launching the other two workers.
            if len(processes) == 1:
                for _ in range(90):
                    result_path = folder / "results.jsonl"
                    if result_path.exists() and result_path.stat().st_size:
                        first = json.loads(result_path.read_text().splitlines()[0])
                        if (first["result"].get("error") or {}).get("code") == "MODEL_API_ERROR":
                            raise ValueError("Ошибка API модели; пакет остановлен. См. первый result и seed log.")
                        break
                    if process.poll() is not None:
                        raise ValueError("Ошибка старта прогона; см. seed log.")
                    time.sleep(1)
                else:
                    raise ValueError("Не получен первый ответ за отведённое время.")
        previous = {}
        while any(process.poll() is None for seed, process, log, folder in processes):
            for seed, process, log, folder in processes:
                path = folder / "summary.json"
                if path.exists():
                    try:
                        summary = json.loads(path.read_text())
                    except json.JSONDecodeError:
                        continue
                    count = summary["cases"]
                    if count % 10 == 0 and previous.get(seed) != count:
                        print("Seed", seed, "обработано", count, flush=True)
                        previous[seed] = count
            time.sleep(5)
        for seed, process, log, folder in processes:
            if process.returncode not in {0, 1}:
                raise ValueError(f"Ошибка конфигурации прогона seed{seed}; см. log.")
            print("Завершён seed", seed, flush=True)
    finally:
        for seed, process, log, folder in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            log.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--freeze", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cases", type=Path, default=ROOT / "evals/onec/golden-v2.jsonl")
    parser.add_argument("--snapshot", type=Path, default=ROOT / "runs/onec-golden-source-v1")
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    parser.add_argument("--legacy-schema", action="store_true")
    parser.add_argument("--planner", choices=["structured", "tools"], default="structured")
    args = parser.parse_args()
    if len(args.seeds) != 3 or len(set(args.seeds)) != 3:
        parser.error("Для сравнения нужны три разных seed.")
    try:
        run(args)
    except (ValueError, OSError) as exc:
        parser.exit(2, str(exc) + "\n")
