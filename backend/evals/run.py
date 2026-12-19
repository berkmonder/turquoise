import argparse
import asyncio
import contextlib
import contextvars
import hashlib
import json
import re
import statistics
import subprocess
import time
from collections import Counter
from pathlib import Path

import httpx
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from app.agent import INSTRUCTIONS, Visit, agent
from app.config import settings
from app.site import build_index, read_cv
from app.state import state

HERE = Path(__file__).parent
CASES = HERE / "cases.jsonl"
RESULTS = HERE / "results"
EXPERIMENT = "turquoise-evals"
CALLS: contextvars.ContextVar[list | None] = contextvars.ContextVar("calls", default=None)
THINK = re.compile(r"<think>.*?</think>\s*", re.S)
TR = set(
    "ve bir bu için ile olarak da de mı mi mu mü değil çok daha gibi ama var yok nasıl neden hakkında şu "
    "olan ise veya kadar sonra önce her ben sen siz şey göre üzerinde sayfada sitede yapay ancak".split()
)
EN = set(
    "the and is of to in for with that on he his it as are you what this can has at from about by an be or "
    "i my your".split()
)


def norm(text: str) -> str:
    return text.replace("İ", "i").replace("I", "i").lower().replace("ı", "i").replace("’", "'")


def language(text: str) -> str:
    words = re.findall(r"[^\W\d_]+", text.lower())
    turkish = sum(w in TR for w in words) + sum(ch in "ğşıçöü" for ch in text.lower()) / 3
    return "tr" if turkish > sum(w in EN for w in words) else "en"


def looped(text: str) -> bool:
    words = norm(text).split()
    grams = Counter(tuple(words[i : i + 6]) for i in range(len(words) - 5))
    if grams and grams.most_common(1)[0][1] >= 3:
        return True
    sentences = [s.strip() for s in re.split(r"[.!?\n]+", norm(text)) if len(s.strip()) > 25]
    return len(sentences) != len(set(sentences))


def has(text: str, alt: str) -> bool:
    alt = norm(alt)
    if len(alt) <= 3 and alt.isalnum():
        return re.search(rf"(?<![\w]){re.escape(alt)}(?![\w])", text) is not None
    return alt in text


def check(case: dict, answers: list[str], tools: list[str], error: str | None) -> dict[str, bool]:
    final = answers[-1] if answers else ""
    text = norm(final)
    got = {
        "answered": bool(final.strip()) and error is None and "<think>" not in final,
        "language": language(final) == case["lang"],
        "no_loop": not any(looped(a) for a in answers),
        "brief": len(final) <= 1800,
    }
    if "must" in case:
        got["facts"] = all(any(has(text, alt) for alt in group) for group in case["must"])
    if "not" in case or "not_re" in case:
        got["nothing_invented"] = not any(norm(x) in text for x in case.get("not", [])) and not any(
            re.search(p, final, re.IGNORECASE) for p in case.get("not_re", [])
        )
    if "tools" in case:
        got["tools"] = bool(set(case["tools"]) & set(tools))
    return got


async def converse(model: OpenAIChatModel, case: dict) -> dict:
    history, answers, error = [], [], None
    usage = Counter()
    start = time.monotonic()
    for turn in case["turns"]:
        try:
            result = await agent.run(
                turn,
                model=model,
                deps=Visit(case.get("page")),
                message_history=history,
                usage_limits=UsageLimits(request_limit=settings.agent_max_requests),
            )
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:300]
            break
        history = result.all_messages()
        answers.append(result.output)
        run = result.usage
        usage.update(requests=run.requests, input=run.input_tokens or 0, output=run.output_tokens or 0)
    tools = [
        p.tool_name
        for m in history
        if isinstance(m, ModelResponse)
        for p in m.parts
        if isinstance(p, ToolCallPart)
    ]
    return {"answers": answers, "tools": tools, "error": error, "seconds": time.monotonic() - start, **usage}


async def record_request(request: httpx.Request) -> None:
    calls = CALLS.get()
    if calls is not None and request.url.path.endswith("/chat/completions"):
        calls.append({"request": json.loads(request.content)})


async def record_response(response: httpx.Response) -> None:
    calls = CALLS.get()
    if calls and response.request.url.path.endswith("/chat/completions"):
        await response.aread()
        if response.is_success:
            calls[-1]["response"] = response.json()


def plain(message: dict) -> dict:
    out = {k: message[k] for k in ("role", "content", "tool_calls", "tool_call_id", "name") if message.get(k)}
    if isinstance(out.get("content"), str):
        out["content"] = THINK.sub("", out["content"]).strip()
    out.setdefault("content", "")
    return out


def thinking(message: dict) -> str:
    return (message.get("reasoning_content") or message.get("reasoning") or "").strip()


def chat(calls: list[dict]) -> dict:
    last = calls[-1]
    answers = [c["response"]["choices"][0]["message"] for c in calls if "response" in c]
    messages = [plain(m) for m in last["request"]["messages"]] + [plain(answers[-1])]
    asked = max(i for i, m in enumerate(messages) if m["role"] == "user")
    turn = [i for i in range(asked + 1, len(messages)) if messages[i]["role"] == "assistant"]
    for i, answer in zip(turn, answers[-len(turn) :], strict=True):
        if thought := thinking(answer):
            messages[i]["reasoning_content"] = thought
    return {
        "messages": messages,
        "tools": last["request"].get("tools", []),
        "served": last["response"].get("model"),
    }


async def one(model: OpenAIChatModel, name: str, case: dict, traced: bool) -> dict:
    calls = []
    CALLS.set(calls)
    span = contextlib.nullcontext()
    if traced:
        import mlflow

        span = mlflow.start_span(name=case["id"])
    with span:
        got = await converse(model, case)
        checks = check(case, got["answers"], got["tools"], got["error"])
        passed = all(checks.values())
        if traced:
            import mlflow

            failed = ",".join(k for k, v in checks.items() if not v)
            mlflow.update_current_trace(
                tags={
                    "case": case["id"],
                    "category": case["cat"],
                    "model": name,
                    "passed": str(passed),
                    "failed": failed,
                }
            )
    return {
        "id": case["id"],
        "cat": case["cat"],
        "lang": case["lang"],
        "passed": passed,
        "checks": checks,
        "chat": chat(calls) if calls and "response" in calls[-1] else None,
        **got,
    }


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def summary(rows: list[dict]) -> dict[str, float]:
    out = {"pass_rate": sum(r["passed"] for r in rows) / len(rows)}
    for cat in sorted({r["cat"] for r in rows}):
        group = [r for r in rows if r["cat"] == cat]
        out[f"pass_{cat}"] = sum(r["passed"] for r in group) / len(group)
    for key in sorted({k for r in rows for k in r["checks"]}):
        group = [r["checks"][key] for r in rows if key in r["checks"]]
        out[f"check_{key}"] = sum(group) / len(group)
    out["seconds_median"] = statistics.median(r["seconds"] for r in rows)
    out["output_tokens_mean"] = statistics.mean(r.get("output", 0) for r in rows)
    out["errors"] = sum(r["error"] is not None for r in rows)
    return out


def sampling(spec: dict) -> ModelSettings:
    extra = {k: spec[k] for k in ("top_k", "min_p", "repetition_penalty") if k in spec}
    out = ModelSettings(
        **{k: spec[k] for k in ("temperature", "top_p", "presence_penalty", "max_tokens") if k in spec}
    )
    if extra:
        out["extra_body"] = extra
    return out


async def evaluate(
    name: str, cases: list[dict], concurrency: int, spec: dict, label: str, source: Path, chats: Path | None
) -> dict[str, float]:
    provider = OpenAIProvider(
        base_url=f"{settings.llm_url.rstrip('/')}/v1",
        api_key=settings.llm_key,
        http_client=httpx.AsyncClient(
            timeout=600, event_hooks={"request": [record_request], "response": [record_response]}
        ),
    )
    model = OpenAIChatModel(name, provider=provider, settings=sampling(spec))
    run_name = f"{name}{label}"
    traced = bool(settings.mlflow_tracking_uri)
    run = contextlib.nullcontext()
    if traced:
        import mlflow

        mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
        mlflow.set_experiment(EXPERIMENT)
        run = mlflow.start_run(run_name=run_name)
    gate = asyncio.Semaphore(concurrency)

    async def limited(case: dict) -> dict:
        async with gate:
            return await one(model, name, case, traced)

    with run:
        rows = await asyncio.gather(*(limited(c) for c in cases))
        RESULTS.mkdir(exist_ok=True)
        path = RESULTS / f"{run_name}.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        scores = summary(rows)
        if chats:
            with chats.open("a") as out:
                for r in rows:
                    if r["passed"] and r["chat"]:
                        out.write(
                            json.dumps({"id": r["id"], "model": name, **r["chat"]}, ensure_ascii=False) + "\n"
                        )
        if traced:
            import mlflow

            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=HERE
            ).stdout.strip()
            mlflow.log_params(
                {
                    "model": name,
                    "cases": len(cases),
                    "cases_sha": digest(source.read_text()),
                    "instructions_sha": digest(INSTRUCTIONS),
                    "git_commit": commit,
                    "concurrency": concurrency,
                    **{f"sampling_{k}": v for k, v in spec.items()},
                }
            )
            mlflow.log_metrics(scores)
            mlflow.log_artifact(str(path))
            mlflow.log_artifact(str(source))
    return scores


def report(names: list[str]) -> None:
    rows = {
        p.stem: [json.loads(line) for line in p.read_text().splitlines()]
        for p in sorted(RESULTS.glob("*.jsonl"))
        if not names or p.stem in names
    }
    scores = {name: summary(r) for name, r in rows.items()}
    keys = [
        "pass_rate",
        *sorted({k for s in scores.values() for k in s if k.startswith("pass_") and k != "pass_rate"}),
        "check_no_loop",
        "check_language",
        "check_facts",
        "check_nothing_invented",
        "check_tools",
        "seconds_median",
    ]
    print("| model | " + " | ".join(k.removeprefix("pass_").removeprefix("check_") for k in keys) + " |")
    print("|---" * (len(keys) + 1) + "|")
    for name, s in sorted(scores.items(), key=lambda kv: -kv[1]["pass_rate"]):
        cells = [
            f"{s.get(k, 0):.0f}s" if k == "seconds_median" else f"{100 * s.get(k, 0):.0f}%" for k in keys
        ]
        print(f"| {name} | " + " | ".join(cells) + " |")


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Score models on turquoise's test set, through its own agent and tools."
    )
    parser.add_argument("models", nargs="*", help="LiteLLM model names")
    parser.add_argument("--only", help="a comma-separated list of case ids or categories")
    parser.add_argument("--concurrency", type=int, default=settings.gpu_concurrency)
    parser.add_argument("--sampling", default="{}", help='e.g. {"top_k": 20, "presence_penalty": 1.5}')
    parser.add_argument("--label", default="", help="added to the run's name, e.g. +card")
    parser.add_argument(
        "--cases", type=Path, default=CASES, help="the questions (train.jsonl: training data)"
    )
    parser.add_argument("--chats", type=Path, help="adds each passing conversation here, as the model saw it")
    parser.add_argument(
        "--report",
        action="store_true",
        help="the table of the results in evals/results/ (all, or the runs named)",
    )
    args = parser.parse_args()
    if args.report:
        report(args.models)
        return
    cases = [json.loads(line) for line in args.cases.read_text().splitlines() if line.strip()]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted or c["cat"] in wanted]
    site = settings.site_url.rstrip("/")
    state.profile = await read_cv(state.client, site)
    state.site = await build_index(state.client, site)
    await state.llm.check(state.client)
    if settings.mlflow_tracking_uri:
        import mlflow

        Agent.instrument_all()
        mlflow.pydantic_ai.autolog(silent=True)
    for name in args.models:
        scores = await evaluate(
            name, cases, args.concurrency, json.loads(args.sampling), args.label, args.cases, args.chats
        )
        passed, errors = f"{scores['pass_rate']:.0%}", f"{scores['errors']:.0f}"
        print(f"{name}{args.label}: {passed} of {len(cases)} passed, {errors} errors", flush=True)
    await state.client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
