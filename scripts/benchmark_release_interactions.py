"""Measure real frontend and authenticated storage boundaries in an isolated synthetic environment."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kardenwort_isolation import OFFLINE_MOCK_PORT, derive_protected_ports, resolve_testing_port  # noqa: E402
from tests.live_asset_firewall import (  # noqa: E402
    disable_live_asset_firewall,
    install_live_asset_firewall,
    load_live_config,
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

TRANSPORT = """<script>
window.EventSource=undefined;
window.__requests=[];
window.fetch=function(url,options){
  __requests.push(String(url));
  return Promise.resolve({ok:true,status:200,json:function(){return Promise.resolve({ok:true,stage:'finished',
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
                _, rows = payload(count)
                adapter.save_session(
                    session_zid=case_zid,
                    slug="performance",
                    source_language="de",
                    target_language="en",
                    source_raw_text="Words.",
                    text_mode="single",
                    headers=HEADERS,
                    data_rows=rows,
                    working_tsv_path=Path(server.resolved_paths["results_dir"]) / (case_zid + "-performance.de.tsv"),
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


def run_benchmark(args: argparse.Namespace) -> int:
    import kardenwort_desk as desk
    from playwright.sync_api import sync_playwright

    output = Path(args.output).resolve() if args.output else (
        Path(tempfile.gettempdir()) / "kardenwort-e7-benchmarks" / f"run-{os.getpid()}"
    )
    output.mkdir(parents=True, exist_ok=True)

    prev_home = os.environ.get("KARDENWORT_HOME")
    prev_sec_file = os.environ.get("KARDENWORT_SECRETS_FILE")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    with tempfile.TemporaryDirectory(prefix="kardenwort-bench-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        secrets_home = tmp_root / ".kardenwort-home"
        secrets_home.mkdir(parents=True, exist_ok=True)
        (secrets_home / "secrets.ini").write_text("", encoding="utf-8")

        install_live_asset_firewall(ROOT)
        os.environ["KARDENWORT_HOME"] = str(secrets_home)
        os.environ.pop("KARDENWORT_SECRETS_FILE", None)
        try:
            result: dict[str, Any] = dict(
                head=head,
                firewall_active=True,
                samples=args.samples,
                sizes=args.sizes,
                browser=[],
                storage=[],
            )
            with sync_playwright() as p:
                browser = p.chromium.launch()
                try:
                    for size in args.sizes:
                        for mode in ("lookup", "container"):
                            profile = output / f"current-{size}-{mode}-init.cpuprofile" if args.profile_init else None
                            case = browser_case(
                                browser,
                                desk,
                                tmp_root / f"browser-{size}-{mode}",
                                size,
                                mode,
                                args.samples,
                                profile,
                            )
                            case["version"] = "current"
                            result["browser"].append(case)
                            (output / "measurements.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                            print(
                                "current",
                                size,
                                mode,
                                json.dumps({k: round(v["p95_ms"], 1) for k, v in case["operations"].items()}),
                                flush=True,
                            )
                finally:
                    browser.close()
            result["storage"] = storage_cases(desk, tmp_root / "storage-performance", args.sizes, args.samples)
            (output / "measurements.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        finally:
            disable_live_asset_firewall()
            if prev_home is None:
                os.environ.pop("KARDENWORT_HOME", None)
            else:
                os.environ["KARDENWORT_HOME"] = prev_home
            if prev_sec_file is not None:
                os.environ["KARDENWORT_SECRETS_FILE"] = prev_sec_file

    print(f"[PASS] benchmark complete (firewall active, output={output / 'measurements.json'})")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 5000])
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--output", default=None, help="Output directory (defaults to system temp dir)")
    parser.add_argument("--profile-init", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_benchmark(args))


if __name__ == "__main__":
    main()
