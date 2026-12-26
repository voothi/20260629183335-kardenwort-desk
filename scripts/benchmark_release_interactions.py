"""Measure real frontend and authenticated storage boundaries in an isolated synthetic environment."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request
import uuid


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kardenwort_isolation import OFFLINE_MOCK_PORT, derive_protected_ports, resolve_testing_port  # noqa: E402
from tests.live_asset_firewall import (  # noqa: E402
    FirewallViolationError,
    OFFLINE_FIREWALL_ACTIVE_ENV,
    OFFLINE_FIREWALL_LOG_ENV,
    OFFLINE_FIREWALL_ROOT_ENV,
    OFFLINE_FIREWALL_SECRETS_ENV,
    UnsafeTestStorageError,
    checked_firewall_lifetime,
    collect_active_policies,
    load_live_config,
    prepare_child_firewall_bootstrap,
    prepare_isolated_browser_launch,
    scoped_env_and_cwd,
    validate_test_storage_paths,
)


HEADERS = [
    "Quotation",
    "WordSource",
    "WordDestination",
    "SentenceSourceIndex",
    "SentenceSource",
    "DeskSelected",
    "TokenOrder",
]
ZID = "20261026055331"
BENCH_TOKEN = "bench-ephemeral-token"

DEFAULT_DOM_OP_P95_BUDGETS_MS: dict[int, float] = {
    100: 250.0,
    1000: 750.0,
    5000: 2500.0,
}
DEFAULT_STORAGE_P95_BUDGET_MS: float = 1000.0
DEFAULT_PYTHON_RENDER_BUDGET_MS: float = 2000.0
DEFAULT_PAGE_INIT_BUDGET_MS: float = 10000.0
RELEASE_BENCH_SIZES: tuple[int, ...] = (100, 1000, 5000)
RELEASE_BENCH_SAMPLES: int = 7
RELEASE_BUDGET_SCALE: float = 1.0
REQUIRED_BROWSER_OPERATIONS: tuple[str, ...] = (
    "membership",
    "idle",
    "filter",
    "selection",
    "translation",
    "bulk",
    "pending_membership",
)
REQUIRED_BROWSER_MODES: tuple[str, ...] = ("lookup", "container")
REQUIRED_STORAGE_BACKENDS: tuple[str, ...] = ("sqlite", "tsv")

TRANSPORT = """<script>
window.EventSource=undefined;
window.__requests=[];
window.fetch=function(url,options){
  __requests.push(String(url));
  var reqSession=(window.AppState&&window.AppState.sessionZid)||'20261026055331';
  try{
    if(options&&typeof options.body==='string'){
      var b=JSON.parse(options.body);if(b&&b.session_zid)reqSession=b.session_zid;
    }
  }catch(e){}
  return Promise.resolve({ok:true,status:200,json:function(){return Promise.resolve({ok:true,stage:'finished',
    session_zid:reqSession,
    shared_selection:{occurrences:{},overview_selections:{}},
    window_ov:Object.assign({},window.AppState.overviewSelections),
    window_occ:Object.assign({},window.AppState.selectedOccurrences)});}});
};
</script>"""


def summary(samples: list[float]) -> dict[str, Any]:
    ordered = sorted(samples)
    return {
        "samples_ms": samples,
        "p50_ms": ordered[len(ordered) // 2],
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1],
    }


def measure(operation, samples: int) -> dict[str, Any]:
    values: list[float] = []
    for _ in range(samples):
        start = time.perf_counter()
        operation()
        values.append((time.perf_counter() - start) * 1000.0)
    return summary(values)


def words(count: int) -> list[str]:
    return ["wort" + "".join(chr(97 + (i // 26**j) % 26) for j in range(4)) for i in range(count)]


def payload(count: int) -> tuple[list[str], list[list[str]]]:
    lemmas = words(count)
    rows = [[lemma, lemma, "translation", str(i + 1), lemma + ".", "0", str(i)] for i, lemma in enumerate(lemmas)]
    return lemmas, rows


def _make_isolated_config(work_dir: Path, desk: Any) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    cfg_path = work_dir / "config.ini"
    live_cfg = load_live_config(ROOT)
    results_dir = work_dir / "results"
    favorites_dir = work_dir / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)
    secrets_file = work_dir / "secrets.ini"
    secrets_file.write_text("", encoding="utf-8")

    for sec in ("environment", "storage", "project_structure", "settings", "server", "secrets"):
        if not live_cfg.has_section(sec):
            live_cfg.add_section(sec)
    for env_key, env_val in list(live_cfg["environment"].items()):
        if env_val and env_val.strip():
            live_cfg.set("environment", env_key, str((ROOT / env_val.strip()).resolve()))
    provider_settings = work_dir / "provider-settings.ini"
    provider_settings.write_text("[Security]\n", encoding="utf-8")
    live_cfg.set("environment", "deepl_settings_file", str(provider_settings))
    if live_cfg.has_option("storage", "fallback_to_tsv"):
        live_cfg.remove_option("storage", "fallback_to_tsv")

    live_cfg.set("secrets", "secrets_file", str(secrets_file))
    live_cfg.set("storage", "backend", "sqlite")
    live_cfg.set("storage", "sqlite_db_path", str(work_dir / "bench.db"))
    live_cfg.set("project_structure", "generated_results_dir", str(results_dir))
    live_cfg.set("settings", "favorites_output_dir", str(favorites_dir))
    live_cfg.set("settings", "anki_mapping_file", str(ROOT / "anki-mapping.ini"))
    live_cfg.set("server", "enabled", "true")
    live_cfg.set("server", "port", "0")
    live_cfg.set("server", "controller_port", "0")
    live_cfg.set("server", "api_key", BENCH_TOKEN)
    with cfg_path.open("w", encoding="utf-8") as handle:
        live_cfg.write(handle)

    config, paths, gd, _ = desk.load_config(cfg_path)
    paths["results_dir"] = results_dir
    return config, paths, gd


def render_fixture(desk: Any, count: int, mode: str, *, work_dir: Path | None = None) -> str:
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="desk-bench-fixture-") as tmp_dir:
            return render_fixture(desk, count, mode, work_dir=Path(tmp_dir))
    lemmas, rows = payload(count)
    config, _, gd = _make_isolated_config(work_dir, desk)
    config.set("server", "enabled", "true")
    config.set("rendering", "filter_selected_only", "false")
    config.set("rendering", "auto_save_on_edit", "false")
    gd.update(
        server_enabled=True,
        filter_selected_only=False,
        auto_save_on_edit=False,
        lemma_columns=["lemma", "translation"],
        sections=["source", "translation", "lemmas"],
    )
    if mode == "lookup":
        ui_cfg = dict(desk.resolve_ui_config(config))
        ui_cfg.update(
            filter_selected_only=False,
            highlight_same_lemma=True,
            auto_save_on_edit=False,
            server_enabled=True,
            has_highlight_col=True,
        )
        ui_cfg.pop("server_api_key", None)
        bootstrap = dict(
            ui_config=ui_cfg,
            session_data=dict(
                session_zid=ZID,
                zid=ZID,
                language="de",
                target_lang="en",
                server_enabled=True,
                is_lookup=True,
                source_text=" ".join(lemmas),
                sentence_translation="A complete translation.",
                headers=HEADERS,
                data_rows=rows,
            ),
            session_zid=ZID,
            zid=ZID,
            language="de",
            target_language="en",
            target_lang="en",
            is_lookup=True,
            headers=HEADERS,
            data_rows=rows,
        )
        return desk.render_declarative_web_shell(bootstrap, theme="dark")

    card_words = [
        dict(
            row_id=i,
            token_order=i,
            sentence_idx=i + 1,
            word=lemma,
            inflected=lemma,
            lemma=lemma,
            sentence_text=lemma + ".",
            translation="translation",
            selected="0",
        )
        for i, lemma in enumerate(lemmas)
    ]
    bootstrap = dict(
        delivery_mode="container",
        sentence_cards=[
            dict(
                seq_num=1,
                sentence_idx=0,
                zid=ZID,
                words=card_words,
                translated_text="A complete translation.",
                selected_ids=[],
            )
        ],
        ui_config=dict(filter_selected_only=False, highlight_same_lemma=True, auto_save_on_edit=False),
        session_data=dict(
            session_zid=ZID,
            zid=ZID,
            language="de",
            target_lang="en",
            server_enabled=True,
            source_text=" ".join(lemmas),
            sentence_translation="A complete translation.",
            headers=HEADERS,
            data_rows=rows,
        ),
    )
    return desk.render_declarative_web_shell(bootstrap, theme="dark")


def browser_case(browser, desk: Any, work_dir: Path, count: int, mode: str, samples: int, profile_path=None):
    start = time.perf_counter()
    html = render_fixture(desk, count, mode, work_dir=work_dir)
    render_ms = (time.perf_counter() - start) * 1000.0
    page = browser.new_page(viewport=dict(width=1280, height=900))
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    profiler = None
    if profile_path:
        profiler = page.context.new_cdp_session(page)
        profiler.send("Profiler.enable")
        profiler.send("Profiler.start")
    start = time.perf_counter()
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT), timeout=120000)
    try:
        page.wait_for_function('typeof applySharedSelection === "function"', timeout=5000)
    except Exception:
        print("Initialization errors:", errors, flush=True)
        raise
    page.wait_for_function(
        'n => document.querySelectorAll("#lemma-table tbody tr[data-row-id]").length === n',
        arg=count,
    )
    initialize_ms = (time.perf_counter() - start) * 1000.0
    if profile_path and profiler is not None:
        profile_path.write_text(json.dumps(profiler.send("Profiler.stop")["profile"]), encoding="utf-8")
        profiler.detach()
    operations = page.evaluate(
        """async ({count,samples}) => {
      const measure = fn => {
        const start = performance.now();
        fn();
        document.body.getBoundingClientRect();
        return performance.now() - start;
      };
      const coords=Array.from(document.querySelectorAll('#lemma-table tbody tr[data-row-id]')).map(r=>({
        sIdx:Number(r.getAttribute('data-sentence-idx')||1),
        tOrd:Number(r.getAttribute('data-token-order')||r.getAttribute('data-row-id')),
        lemma:r.querySelector('[data-col="WordSource"]').textContent.trim().toLowerCase()
      }));
      const membership=selected=>{
        const occurrences={};
        const overview_selections={};
        for(const c of coords){
          const key=c.sIdx+':'+c.tOrd;
          occurrences[key]={sentence_index:c.sIdx,token_order:c.tOrd,lemma:c.lemma,pos:'',selected:Boolean(selected)};
          if(selected) overview_selections[key]={sentence_index:c.sIdx,token_order:c.tOrd,selected:true};
        }
        return {occurrences,overview_selections};
      };
      const result={membership:[],idle:[],filter:[],selection:[],translation:[],bulk:[],pending_membership:[]};
      const text='A complete translated sentence. '.repeat(Math.max(20,Math.floor(count/4)));
      for(let i=0;i<samples;i++){
        result.membership.push(measure(()=>applySharedSelection(membership(i%2===0))));
        if(isDirty()) throw new Error('Membership projection echoed local intent');
        result.idle.push(measure(()=>applySharedSelection(membership(i%2===0))));
        result.filter.push(measure(()=>{setFilterSelectedOnly(true);setFilterSelectedOnly(false);}));
        result.selection.push(measure(()=>{toggleRowSelection(0,i%2!==0);toggleRowSelection(0,i%2===0);}));
        result.translation.push(measure(()=>receiveUpdate({stage:'translated_text',translatedText:text+(i%2?'Next.':'End.')})));
        result.bulk.push(measure(()=>{selectAllRows();clearAllSelections();}));
        await flushPendingSaves();
        selectAllRows();
        result.pending_membership.push(measure(()=>applySharedSelection(membership(false))));
        const activeStore=(typeof getActiveCardSentenceIdx==='function' && getActiveCardSentenceIdx()===0)
          ? AppState.overviewSelections : AppState.selectedOccurrences;
        if(Object.keys(activeStore).filter(k=>activeStore[k]).length!==count || !isDirty())
          throw new Error('Authoritative read discarded pending selection');
        await flushPendingSaves();
      }
      const element=document.getElementById('translation-container');
      const finalStore=(typeof getActiveCardSentenceIdx==='function' && getActiveCardSentenceIdx()===0)
        ? AppState.overviewSelections : AppState.selectedOccurrences;
      return {times:result,rows:coords.length,scrollbar:element.scrollHeight>element.clientHeight,
              dirty:isDirty(),selection:finalStore,requests:__requests};
    }""",
        dict(count=count, samples=samples),
    )
    assert not errors, errors
    assert not operations["scrollbar"] and not operations["dirty"], operations
    timings = {key: summary(value) for key, value in operations.pop("times").items()}
    page.close()
    return dict(
        rows=count,
        mode=mode,
        python_render_ms=render_ms,
        page_initialize_ms=initialize_ms,
        operations=timings,
        invariants=dict(
            rows=operations["rows"],
            no_inner_scroll=True,
            clean_after_save=True,
            no_page_errors=True,
        ),
    )


def _post_json(base_url: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Token": BENCH_TOKEN},
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=15.0)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        return resp.status, json.loads(resp.read().decode("utf-8", errors="replace"))


@contextmanager
def _isolated_bench_controller(work_dir: Path, desk: Any) -> Iterator[tuple[str, Any]]:
    from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter
    from kardenwort_state_runtime import refresh_preferences

    class _BenchHandler(ControllerRequestHandler):
        protocol_version = "HTTP/1.0"

    live_cfg = load_live_config(ROOT)
    protected = derive_protected_ports(live_cfg)
    testing_port = resolve_testing_port(live_cfg, "controller_port", protected)
    if testing_port == OFFLINE_MOCK_PORT:
        raise ValueError(f"Benchmark controller port {testing_port} collides with OFFLINE_MOCK_PORT")
    config, paths, gd = _make_isolated_config(work_dir, desk)

    ThreadingHTTPServer.request_queue_size = 64
    server = None
    if testing_port != 0:
        server = ThreadingHTTPServer(("127.0.0.1", testing_port), _BenchHandler)
    else:
        for _ in range(32):
            candidate = ThreadingHTTPServer(("127.0.0.1", 0), _BenchHandler)
            bound = int(candidate.server_address[1])
            if bound not in protected and bound != OFFLINE_MOCK_PORT:
                server = candidate
                break
            candidate.server_close()
    if server is None:
        raise RuntimeError("Failed to bind isolated benchmark controller outside protected ports")
    server.daemon_threads = True
    bound_port = int(server.server_address[1])
    config.set("server", "port", str(bound_port))
    config.set("server", "controller_port", str(bound_port))

    gd = dict(gd)
    gd.update(
        server_enabled=True,
        server_api_key=BENCH_TOKEN,
        server_host="127.0.0.1",
        server_port=bound_port,
        run_intellifiller=False,
    )
    server.config = config
    server.resolved_paths = paths
    server.goldendict = gd
    server.api_key = BENCH_TOKEN
    server.external_secrets = ()
    server.seq_counter = 0
    server.seq_lock = threading.Lock()
    server.start_time = time.time()
    server.arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
    server.arbiter.goldendict = gd
    server.supervisor = ProcessSupervisor(config, paths, enabled=False)
    server.wordfill = desk.resolve_wordfill_config(config, paths)
    refresh_preferences(config, paths)
    server.ui_cfg = desk.resolve_ui_config(config)

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{bound_port}", server
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.supervisor.job.close()
        server.server_close()


def _storage_case_zid(backend_idx: int, size_idx: int) -> str:
    return f"{int(ZID) + (backend_idx * 100) + size_idx:014d}"


def storage_cases(desk: Any, directory: Path, sizes: list[int], samples: int) -> list[dict[str, Any]]:
    directory.mkdir(parents=True, exist_ok=True)
    cases: list[dict[str, Any]] = []
    with _isolated_bench_controller(directory, desk) as (url, server):
        for backend_idx, backend in enumerate(("sqlite", "tsv")):
            server.config.set("storage", "backend", backend)
            server.resolved_paths["storage_backend"] = backend
            adapter = desk.get_storage_adapter(server.config, server.resolved_paths)
            server.arbiter.storage_adapter = adapter
            for size_idx, count in enumerate(sizes):
                case_zid = _storage_case_zid(backend_idx, size_idx)
                lemmas, rows = payload(count)
                adapter.save_session(
                    session_zid=case_zid,
                    slug="performance",
                    source_language="de",
                    target_language="en",
                    source_raw_text="\n".join(lemma + "." for lemma in lemmas),
                    text_mode="multi",
                    headers=HEADERS,
                    data_rows=rows,
                    working_tsv_path=Path(server.resolved_paths["results_dir"]) / (case_zid + "-performance.de.tsv"),
                    save_mode="replace",
                )

                def read(client=None, *, zid=case_zid):
                    start = time.perf_counter()
                    body: dict[str, Any] = dict(session_zid=zid, accept_updates=False)
                    if client:
                        body["client_id"] = client
                    status, response = _post_json(url, "/internal/selection", body)
                    assert status == 200, response
                    resp_data = response.get("data") or response
                    assert len(resp_data["shared_selection"]["occurrences"]) == count
                    return (time.perf_counter() - start) * 1000.0

                cold = measure(read, 1)
                warm = measure(read, samples)
                concurrent: dict[int, Any] = {}
                for clients in (2, 8):
                    requests: list[float] = []
                    with ThreadPoolExecutor(max_workers=clients) as pool:
                        batch = measure(
                            lambda: requests.extend(
                                pool.map(read, [f"performance-{i}" for i in range(clients)])
                            ),
                            samples,
                        )
                    concurrent[clients] = dict(batch, requests=summary(requests))
                cases.append(
                    dict(
                        backend=backend,
                        rows=count,
                        cold=cold,
                        warm=warm,
                        two_clients=concurrent[2],
                        eight_clients=concurrent[8],
                    )
                )
    return cases


def _dom_op_budget_for_rows(rows: int) -> float:
    if rows in DEFAULT_DOM_OP_P95_BUDGETS_MS:
        return DEFAULT_DOM_OP_P95_BUDGETS_MS[rows]
    if rows <= 100:
        return 250.0
    if rows <= 1000:
        return 750.0
    return max(2500.0, rows * 0.5)


def _validate_budget_scale(scale: Any) -> float:
    if isinstance(scale, bool) or not isinstance(scale, (int, float)):
        raise ValueError(f"budget_scale must be a positive finite number, got {scale!r}")
    value = float(scale)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"budget_scale must be positive and finite, got {scale!r}")
    return value


def _extract_nonneg_finite_metric(container: Any, key: str, label: str) -> tuple[float | None, str | None]:
    if not isinstance(container, dict) or key not in container:
        return None, f"{label}: missing required metric '{key}'"
    raw = container[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, f"{label}: non-numeric metric '{key}'={raw!r}"
    value = float(raw)
    if not math.isfinite(value) or value < 0.0:
        return None, f"{label}: invalid metric '{key}'={raw!r} (must be finite and >= 0)"
    return value, None


def _check_samples_array(container: Any, min_samples: int, label: str) -> str | None:
    if not isinstance(container, dict):
        return f"{label}: missing measurement mapping"
    arr = container.get("samples_ms")
    if not isinstance(arr, list) or len(arr) < min_samples:
        got = len(arr) if isinstance(arr, list) else type(arr).__name__
        return f"{label}: shortened or missing samples_ms (expected >= {min_samples}, got {got})"
    for idx, val in enumerate(arr):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0.0:
            return f"{label}: invalid sample[{idx}]={val!r}"
    return None


def _check_browser_case_budgets(
    case: dict[str, Any],
    scale: float,
    *,
    require_complete: bool = False,
    expected_samples: int | None = None,
) -> list[str]:
    violations: list[str] = []
    if not isinstance(case, dict):
        return ["browser case entry must be a mapping"]
    rows_raw = case.get("rows")
    if isinstance(rows_raw, bool) or not isinstance(rows_raw, int) or rows_raw <= 0:
        return [f"browser case missing positive integer rows: {rows_raw!r}"]
    rows = rows_raw
    mode = str(case.get("mode") or "")
    if not mode:
        violations.append(f"browser[{rows}]: missing mode")
        mode = "unknown"
    render_limit = DEFAULT_PYTHON_RENDER_BUDGET_MS * scale
    init_limit = DEFAULT_PAGE_INIT_BUDGET_MS * scale
    render_ms, render_err = _extract_nonneg_finite_metric(case, "python_render_ms", f"browser[{rows}/{mode}]")
    if render_err:
        violations.append(render_err)
    elif render_ms is not None and render_ms > render_limit:
        violations.append(f"browser[{rows}/{mode}].python_render_ms={render_ms:.1f}ms > {render_limit:.1f}ms")
    init_ms, init_err = _extract_nonneg_finite_metric(case, "page_initialize_ms", f"browser[{rows}/{mode}]")
    if init_err:
        violations.append(init_err)
    elif init_ms is not None and init_ms > init_limit:
        violations.append(f"browser[{rows}/{mode}].page_initialize_ms={init_ms:.1f}ms > {init_limit:.1f}ms")

    if require_complete:
        inv = case.get("invariants")
        if not isinstance(inv, dict) or inv.get("no_page_errors") is not True or inv.get("rows") != rows:
            violations.append(f"browser[{rows}/{mode}]: missing or failed browser invariants")

    ops = case.get("operations")
    if not isinstance(ops, dict) or not ops:
        violations.append(f"browser[{rows}/{mode}]: missing or empty operations map")
        return violations
    if require_complete:
        missing_ops = [op for op in REQUIRED_BROWSER_OPERATIONS if op not in ops]
        if missing_ops:
            violations.append(f"browser[{rows}/{mode}]: missing required operation(s): {', '.join(missing_ops)}")
    op_limit = _dom_op_budget_for_rows(rows) * scale
    for op_name, stats in ops.items():
        if require_complete and expected_samples is not None:
            s_err = _check_samples_array(stats, expected_samples, f"browser[{rows}/{mode}].{op_name}")
            if s_err:
                violations.append(s_err)
        p95, op_err = _extract_nonneg_finite_metric(stats, "p95_ms", f"browser[{rows}/{mode}].{op_name}")
        if op_err:
            violations.append(op_err)
        elif p95 is not None and p95 > op_limit:
            violations.append(f"browser[{rows}/{mode}].{op_name}.p95_ms={p95:.1f}ms > {op_limit:.1f}ms")
    return violations


def _check_storage_case_budgets(
    case: dict[str, Any],
    scale: float,
    *,
    require_complete: bool = False,
    expected_samples: int | None = None,
) -> list[str]:
    violations: list[str] = []
    if not isinstance(case, dict):
        return ["storage case entry must be a mapping"]
    backend = str(case.get("backend") or "")
    rows_raw = case.get("rows")
    if isinstance(rows_raw, bool) or not isinstance(rows_raw, int) or rows_raw <= 0:
        return [f"storage[{backend or 'unknown'}]: missing positive integer rows: {rows_raw!r}"]
    if not backend:
        violations.append(f"storage[{rows_raw}]: missing backend")
        backend = "unknown"
    rows = rows_raw
    limit = DEFAULT_STORAGE_P95_BUDGET_MS * scale
    for metric in ("cold", "warm"):
        if require_complete and expected_samples is not None:
            min_n = 1 if metric == "cold" else expected_samples
            s_err = _check_samples_array(case.get(metric), min_n, f"storage[{backend}/{rows}].{metric}")
            if s_err:
                violations.append(s_err)
        p95, err = _extract_nonneg_finite_metric(case.get(metric), "p95_ms", f"storage[{backend}/{rows}].{metric}")
        if err:
            violations.append(err)
        elif p95 is not None and p95 > limit:
            violations.append(f"storage[{backend}/{rows}].{metric}.p95_ms={p95:.1f}ms > {limit:.1f}ms")
    if require_complete:
        for metric in ("two_clients", "eight_clients"):
            if expected_samples is not None:
                s_err = _check_samples_array(case.get(metric), expected_samples, f"storage[{backend}/{rows}].{metric}")
                if s_err:
                    violations.append(s_err)
            _, err = _extract_nonneg_finite_metric(case.get(metric), "p95_ms", f"storage[{backend}/{rows}].{metric}")
            if err:
                violations.append(err)
    return violations


def _check_case_completeness(
    browser_cases: list[Any],
    storage_cases_list: list[Any],
    expected_sizes: list[int] | tuple[int, ...] | None,
) -> list[str]:
    if not expected_sizes:
        return []
    violations: list[str] = []
    seen_browser_list = [
        (c.get("rows"), c.get("mode")) for c in browser_cases if isinstance(c, dict)
    ]
    if len(seen_browser_list) != len(set(seen_browser_list)):
        violations.append("duplicate browser benchmark case entries detected")
    seen_browser = set(seen_browser_list)
    for size in expected_sizes:
        for mode in REQUIRED_BROWSER_MODES:
            if (size, mode) not in seen_browser:
                violations.append(f"missing required browser benchmark case: rows={size}, mode={mode}")
    seen_storage_list = [
        (c.get("backend"), c.get("rows")) for c in storage_cases_list if isinstance(c, dict)
    ]
    if len(seen_storage_list) != len(set(seen_storage_list)):
        violations.append("duplicate storage benchmark case entries detected")
    seen_storage = set(seen_storage_list)
    for backend in REQUIRED_STORAGE_BACKENDS:
        for size in expected_sizes:
            if (backend, size) not in seen_storage:
                violations.append(f"missing required storage benchmark case: backend={backend}, rows={size}")
    return violations


def evaluate_latency_budgets(
    result: dict[str, Any],
    *,
    budget_scale: float = 1.0,
    require_complete: bool = False,
    expected_sizes: list[int] | tuple[int, ...] | None = None,
    expected_samples: int | None = None,
) -> list[str]:
    """Return human-readable violations for missing/invalid metrics or latencies exceeding p95 ceilings."""
    scale = _validate_budget_scale(budget_scale)
    if not isinstance(result, dict):
        return ["benchmark result payload must be a mapping"]
    violations: list[str] = []
    browser_cases = result.get("browser")
    storage_list = result.get("storage")
    if not isinstance(browser_cases, list) or not browser_cases:
        violations.append("missing required browser benchmark cases")
        browser_cases = []
    if not isinstance(storage_list, list) or not storage_list:
        violations.append("missing required storage benchmark cases")
        storage_list = []
    for case in browser_cases:
        violations.extend(
            _check_browser_case_budgets(
                case, scale, require_complete=require_complete, expected_samples=expected_samples
            )
        )
    for case in storage_list:
        violations.extend(
            _check_storage_case_budgets(
                case, scale, require_complete=require_complete, expected_samples=expected_samples
            )
        )
    if require_complete:
        violations.extend(_check_case_completeness(browser_cases, storage_list, expected_sizes))
    return violations


def is_release_benchmark_profile(sizes: list[int] | tuple[int, ...], samples: int, budget_scale: float) -> bool:
    """Return True only when benchmark parameters match the approved release certification profile."""
    return (
        tuple(sizes) == RELEASE_BENCH_SIZES
        and isinstance(samples, int)
        and not isinstance(samples, bool)
        and samples >= RELEASE_BENCH_SAMPLES
        and float(budget_scale) == RELEASE_BUDGET_SCALE
    )


def _cleanup_default_temp_dir(path: Path) -> tuple[bool, str | None]:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if path.exists():
        return False, f"directory still present after removal: {path}"
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return True, None


def run_benchmark(
    args: argparse.Namespace,
    *,
    repo_root: Path | None = None,
    workload_hook: Any = None,
    teardown_hook: Any = None,
) -> int:
    import kardenwort_desk as desk
    from playwright.sync_api import sync_playwright

    effective_root = Path(
        repo_root if repo_root is not None else (getattr(args, "repo_root", None) or ROOT)
    ).resolve()
    budget_scale = _validate_budget_scale(getattr(args, "budget_scale", 1.0))
    sizes = list(getattr(args, "sizes", []) or [])
    if not sizes or any(isinstance(s, bool) or not isinstance(s, int) or s <= 0 for s in sizes):
        raise ValueError(f"--sizes must be non-empty positive integers, got {sizes!r}")
    samples = getattr(args, "samples", 7)
    if isinstance(samples, bool) or not isinstance(samples, int) or samples <= 0:
        raise ValueError(f"--samples must be a positive integer, got {samples!r}")

    enforce_budgets = not bool(getattr(args, "no_enforce_budgets", False))
    explicit_output = bool(args.output)
    policies = collect_active_policies(effective_root)
    try:
        validate_test_storage_paths(
            policies,
            extra_paths={"output": args.output},
        )
    except UnsafeTestStorageError as exc:
        print(f"[FAIL] benchmark unsafe storage path: {exc}", flush=True)
        return 1

    output = Path(args.output).resolve() if explicit_output else (
        Path(tempfile.gettempdir()) / "kardenwort-e7-benchmarks" / f"run-{os.getpid()}"
    )
    output.mkdir(parents=True, exist_ok=True)
    measurements_path = output / "measurements.json"

    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    head = head_proc.stdout.strip()

    run_id = str(getattr(args, "run_id", None) or f"bench-{uuid.uuid4().hex[:12]}")
    release_profile_match = is_release_benchmark_profile(sizes, samples, budget_scale)
    started_at = datetime.now(timezone.utc).isoformat()
    result: dict[str, Any] = dict(
        schema_version=1,
        run_id=run_id,
        head=head,
        started_at=started_at,
        finished_at=None,
        finalized=False,
        exit_code=1,
        firewall_active=True,
        samples=samples,
        sizes=sizes,
        budget_scale=budget_scale,
        enforce_budgets=enforce_budgets,
        release_profile=release_profile_match,
        release_certifying=False,
        browser=[],
        storage=[],
        budget_violations=[],
        firewall_violations=[],
        firewall_violation_total=0,
        error=None,
    )
    violations: list[str] = []
    firewall_error: FirewallViolationError | None = None
    runtime_error: BaseException | None = None

    with tempfile.TemporaryDirectory(prefix="kardenwort-bench-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        secrets_home = tmp_root / ".kardenwort-home"
        secrets_home.mkdir(parents=True, exist_ok=True)
        (secrets_home / "secrets.ini").write_text("", encoding="utf-8")
        launch_args, iso_env, _, browser_cwd = prepare_isolated_browser_launch(
            tmp_root / "logs",
            tmp_root / "browser_cwd",
            policies=policies,
        )
        fw_dir = tmp_root / "offline_firewall"
        violation_log = fw_dir / "child_violations.jsonl"
        boot_dir = prepare_child_firewall_bootstrap(fw_dir / "bootstrap", effective_root, violation_log)
        existing_pp = os.environ.get("PYTHONPATH", "")
        pp_parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
        for entry in (str(ROOT), str(boot_dir)):
            if entry in pp_parts:
                pp_parts.remove(entry)
        child_pp = os.pathsep.join([str(boot_dir), str(ROOT), *pp_parts])
        scoped_env = {
            "KARDENWORT_HOME": str(secrets_home),
            "KARDENWORT_SECRETS_FILE": None,
            "SSLKEYLOGFILE": None,
            "CHROME_LOG_FILE": iso_env["CHROME_LOG_FILE"],
            "PYTHONPATH": child_pp,
            OFFLINE_FIREWALL_ACTIVE_ENV: "1",
            OFFLINE_FIREWALL_ROOT_ENV: str(effective_root),
            OFFLINE_FIREWALL_LOG_ENV: str(violation_log),
            OFFLINE_FIREWALL_SECRETS_ENV: policies[0].live_secrets_path,
        }

        try:
            with scoped_env_and_cwd(scoped_env):
                with checked_firewall_lifetime(
                    effective_root,
                    policy=policies[0],
                    extra_policies=policies[1:],
                    on_teardown=teardown_hook,
                    violation_log_path=violation_log,
                ):
                    with scoped_env_and_cwd(
                        {"SSLKEYLOGFILE": None, "CHROME_LOG_FILE": iso_env["CHROME_LOG_FILE"]},
                        cwd=browser_cwd,
                    ):
                        pw_cm = sync_playwright()
                        p = pw_cm.start()
                    try:
                        browser = p.chromium.launch(args=launch_args, env=iso_env)
                        try:
                            for size in sizes:
                                for mode in REQUIRED_BROWSER_MODES:
                                    profile = (
                                        output / f"current-{size}-{mode}-init.cpuprofile"
                                        if args.profile_init
                                        else None
                                    )
                                    case = browser_case(
                                        browser,
                                        desk,
                                        tmp_root / f"browser-{size}-{mode}",
                                        size,
                                        mode,
                                        samples,
                                        profile,
                                    )
                                    case["version"] = "current"
                                    result["browser"].append(case)
                                    measurements_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
                                    print(
                                        "current",
                                        size,
                                        mode,
                                        json.dumps({k: round(v["p95_ms"], 1) for k, v in case["operations"].items()}),
                                        flush=True,
                                    )
                        finally:
                            browser.close()
                    finally:
                        pw_cm.__exit__(None, None, None)
                    result["storage"] = storage_cases(desk, tmp_root / "storage-performance", sizes, samples)
                    if workload_hook is not None:
                        workload_hook(tmp_root, result)
                    completeness_and_budget = evaluate_latency_budgets(
                        result,
                        budget_scale=budget_scale,
                        require_complete=True,
                        expected_sizes=sizes,
                        expected_samples=samples,
                    )
                    if enforce_budgets:
                        violations = completeness_and_budget
                    else:
                        # Completeness/validity checks still run even under --no-enforce-budgets diagnostic mode.
                        violations = [
                            v for v in completeness_and_budget if " > " not in v
                        ]
                    result["budget_violations"] = violations
        except FirewallViolationError as fw_exc:
            firewall_error = fw_exc
            result["firewall_violations"] = list(fw_exc.violations)
            result["firewall_violation_total"] = fw_exc.total_count
            result["error"] = str(fw_exc)
        except BaseException as exc:
            runtime_error = exc
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            succeeded = (firewall_error is None) and (runtime_error is None) and (not violations)
            result["finalized"] = True
            result["finished_at"] = datetime.now(timezone.utc).isoformat()
            result["exit_code"] = 0 if succeeded else 1
            result["release_certifying"] = bool(
                succeeded and enforce_budgets and release_profile_match
            )
            measurements_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    if firewall_error is not None:
        print(f"[FAIL] benchmark firewall violation(s) detected:\n{firewall_error}", flush=True)
        return 1
    if runtime_error is not None:
        print(f"[FAIL] benchmark error: {type(runtime_error).__name__}: {runtime_error}", flush=True)
        return 1
    if violations:
        for item in violations:
            print(f"[BUDGET EXCEEDED] {item}", flush=True)
        print(
            f"[FAIL] benchmark latency/completeness gate failed ({len(violations)} violation(s), "
            f"output={measurements_path})"
        )
        return 1

    if not explicit_output:
        cleaned, clean_err = _cleanup_default_temp_dir(output)
        if not cleaned:
            print(f"[FAIL] benchmark temp output cleanup failed ({output}): {clean_err}", flush=True)
            return 1
        if enforce_budgets:
            print("[PASS] benchmark complete (firewall active, budgets_enforced=True, cleaned temp output)")
        else:
            print(
                "[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets, "
                "firewall active, cleaned temp output)"
            )
    else:
        if not measurements_path.is_file():
            print(f"[FAIL] benchmark explicit output missing at {measurements_path}", flush=True)
            return 1
        if enforce_budgets:
            print(
                f"[PASS] benchmark complete (firewall active, budgets_enforced=True, "
                f"output={measurements_path})"
            )
        else:
            print(
                f"[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets, "
                f"firewall active, output={measurements_path})"
            )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 5000])
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--output", default=None, help="Output directory (defaults to system temp dir)")
    parser.add_argument("--profile-init", action="store_true")
    parser.add_argument("--repo-root", default=None, help="Override protected repo root (isolated process tests)")
    parser.add_argument(
        "--budget-scale",
        type=float,
        default=1.0,
        help="Multiplier applied to workstation-safe p95_ms latency budgets (default: 1.0)",
    )
    parser.add_argument(
        "--no-enforce-budgets",
        action="store_true",
        default=False,
        help="Diagnostic opt-out (non-certifying): report measurements without failing p95_ms ceilings",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional run identifier bound into finalized measurements.json",
    )
    return parser


def main() -> None:
    args = build_arg_parser().parse_args()
    raise SystemExit(run_benchmark(args))


if __name__ == "__main__":
    main()
