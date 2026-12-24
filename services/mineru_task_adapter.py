"""MinerU /v1/tasks backend. No cloud-v4 fallback or implicit resubmission.

Every parse() owns one provider task. Reads/downloads may retry; ambiguous
creation is surfaced rather than creating an unknown duplicate. Secrets stay
in constructor/settings, never in execution params, errors, or engine metadata.
"""
import asyncio
import hashlib
import io
import json
import math
import os
import stat
import tempfile
import time
import zipfile
from pathlib import Path
from typing import NamedTuple, Optional
from urllib.parse import urljoin, urlsplit

import httpx

from config.settings import settings
from services.document_ingestion import (
    NATIVE_DOCUMENT_FORMATS,
    TEXT_FAMILY,
    TEXT_FORMAT_EXTENSIONS,
    resolve_physical_format,
)
from services.mineru_task_normalizer import normalize_task_output
from services.native_rows import NATIVE_ROWS_VERSION
from services.parse_result import ParseResult
from services.parser_adapter import ParserAdapter, ParserAdapterError
from services.source_page_index import compact_page_ranges, read_source_pages

BACKEND = "mineru-task-api"
# mineru-api（mineru.net 托管 API）已退役：旧 Revision / 执行快照里写着它、或没写 backend 的参数，
# 一律按 task 路径解析，不再有第二条解析路径。
RETIRED_BACKEND = "mineru-api"
FIRST_POLL_SECONDS = 0.2
TERMINAL ={"completed", "partial", "failed", "canceled"}
STATES = TERMINAL | {"waiting-file", "pending", "running"}
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_ZIP_BYTES = MAX_UNPACKED_BYTES  # mostly JPEG crops, which barely compress
NATIVE_PDF_FIRST_POLICY_V1 = "native_pdf_first_v1"
NATIVE_PDF_FIRST_POLICY_V2 = "native_pdf_first_v2"
NATIVE_PDF_FIRST_POLICY_V3 = "native_pdf_first_v3"
NATIVE_PDF_FIRST_POLICY = "native_pdf_first_v4"
# v3 and v4 look for visual pages without text and let MinerU choose text or OCR on the Flash route.
VISUAL_PAGE_POLICIES = (NATIVE_PDF_FIRST_POLICY_V3, NATIVE_PDF_FIRST_POLICY)
MAX_SPLIT_RUNS = 8  # a v4 page split with more runs than this falls back to one whole-selection OCR task
NATIVE_PDF_MIN_TEXT_CHARACTERS = 40
NATIVE_PDF_VISUAL_PAGE_COVERAGE = 0.5


class MinerUTaskApiError(ParserAdapterError):
    """Not retried by parse_with_retry: doing so could submit another task."""


def runs_on_task_backend(params):
    return (params or {}).get("backend") in (None, "", BACKEND, RETIRED_BACKEND)


def adopt_retired_backend(params):
    """Frozen parse params (Revision / execution snapshot) that name the retired backend, or none, run on the task path."""
    if (params or {}).get("backend") in (None, "", RETIRED_BACKEND):
        return effective_task_params(params)
    return params


def effective_task_params(params):
    result = dict(params or {})
    tier_was_explicit = result.get("tier") not in (None, "")
    if result.get("model_version") == "vlm" and not tier_was_explicit:
        # Task API 按档位选模型，没有 vlm 这个参数；高精度对应 standard 档（小模型 + VLM），
        # 显式选档，不再走原生 PDF 优先的自动选档。
        result["tier"] = "standard"
        tier_was_explicit = True
    result["backend"] = BACKEND
    result["tier"] = result.get("tier") or settings.MINERU_TASK_TIER
    result["method"] = result.get("method") or "auto"
    # The shared parse default polls every 5 s for mineru.net; the self-hosted service polls at least as often as Settings.
    poll = result.get("poll_interval_seconds")
    result["poll_interval_seconds"] = settings.MINERU_POLL_INTERVAL_SECONDS if poll is None else min(float(poll), settings.MINERU_POLL_INTERVAL_SECONDS)
    if result.get("model_version") not in (None, "pipeline", "vlm"):
        raise MinerUTaskApiError("Task backend does not implement legacy model_version; select tier explicitly")
    service = result.get("task_service_origin") or settings.MINERU_TASK_BASE_URL
    if service:
        parsed = urlsplit(service)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or
                parsed.password or parsed.query or parsed.fragment):
            raise MinerUTaskApiError("Invalid task service identity")
        result["task_service_origin"] = service.rstrip("/")
    if result["tier"] not in {"flash", "basic", "standard", "advanced"}:
        raise MinerUTaskApiError("Unsupported MinerU task tier")
    if result["method"] not in {"auto", "txt", "ocr"}:
        raise MinerUTaskApiError("Unsupported MinerU task OCR mode")
    if "source_policy" in result:
        if result["source_policy"] not in (
                NATIVE_PDF_FIRST_POLICY_V1, NATIVE_PDF_FIRST_POLICY_V2, NATIVE_PDF_FIRST_POLICY_V3, NATIVE_PDF_FIRST_POLICY):
            raise MinerUTaskApiError("Unsupported MinerU task source policy")
        if result["tier"] != "standard" or result["method"] != "auto":
            raise MinerUTaskApiError("Native PDF source policy requires standard/auto")
    elif not tier_was_explicit and result["tier"] == "standard" and result["method"] == "auto":
        result["source_policy"] = NATIVE_PDF_FIRST_POLICY
    return result


def _selected_pages(value):
    if not value:
        return None
    import re
    pages = set()
    for token in str(value).split(","):
        match = re.fullmatch(r"([1-9]\d*)(?:-([1-9]\d*))?", token.strip())
        if not match:
            raise MinerUTaskApiError("Use resolved positive physical page ranges for task parsing")
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first or last - first > 10000:
            raise MinerUTaskApiError("Invalid task page range")
        pages.update(range(first, last + 1))
    return sorted(pages)


def _pdf_page_count(file_path):
    from services.pdfium_pdf import pdfium_document

    with pdfium_document(file_path) as document:
        return len(document)


async def _task_page_count(file_path, physical_format, requested):
    """Pages MinerU will process, for sizing the task timeout; None when unknown (Office files, unreadable PDFs)."""
    if requested is not None:
        return len(requested)
    if physical_format is None or physical_format.format != "pdf":
        return None
    try:
        return await asyncio.to_thread(_pdf_page_count, file_path)
    except Exception:
        return None


def task_timeout_seconds(base, pages):
    """The frozen timeout is a floor; large documents get PAGES x seconds-per-page, up to the configured cap.

    Never shortens an explicit timeout that is already above the cap.
    """
    if not pages:
        return base
    return max(base, min(settings.MINERU_PARSE_TIMEOUT_MAX_SECONDS, pages * settings.MINERU_PARSE_SECONDS_PER_PAGE))


def next_poll_delay(waited, poll):
    """Seconds until the next status check: a tenth of the wait so far, from FIRST_POLL_SECONDS up to the frozen interval.

    A text PDF often finishes within a second or two, where a fixed interval is a large share of the wait.
    """
    return min(poll, max(FIRST_POLL_SECONDS, waited / 10))


def _pdf_visual_pages(file_path, page_numbers):
    """Pages whose images or drawings cover most of the page; Flash native parsing would lose them."""
    from services.pdfium_pdf import visual_page_numbers

    return visual_page_numbers(file_path, page_numbers, NATIVE_PDF_VISUAL_PAGE_COVERAGE)


def _page_runs(pages, visual):
    """Maximal runs of consecutive physical pages of one kind, in page order; a skipped page also ends a run."""
    runs = []
    for number in pages:
        kind = "visual" if number in visual else "native"
        if runs and runs[-1][0] == kind and runs[-1][1][-1] + 1 == number:
            runs[-1][1].append(number)
        else:
            runs.append((kind, [number]))
    return runs


async def _native_pdf_first_selection(file_path, physical_format, requested_pages, policy):
    selection = {
        "version": policy,
        "min_text_characters": NATIVE_PDF_MIN_TEXT_CHARACTERS,
        "page_text_characters": {},
        "evaluated_pages": list(requested_pages or []),
        "probe_attempted": False,
        "reason": "non_pdf",
    }
    if physical_format is None or physical_format.format != "pdf":
        if physical_format is not None and physical_format.format in NATIVE_DOCUMENT_FORMATS:
            selection["reason"] = "native_office"
        return selection

    selection["probe_attempted"] = True
    try:
        pages = await read_source_pages(file_path)
        numbers = [page.page_no for page in pages]
        counts = {page.page_no: sum(not character.isspace() for character in page.text) for page in pages}
    except Exception as exc:
        selection.update(reason="probe_failed", error_type=type(exc).__name__)
        return selection

    selection["page_text_characters"] = {str(number): count for number, count in counts.items()}
    if (not numbers or any(type(number) is not int or number < 1 for number in numbers)
            or sorted(numbers) != list(range(1, len(numbers) + 1))):
        selection["reason"] = "incomplete_page_inventory"
        return selection
    evaluated = list(requested_pages) if requested_pages is not None else sorted(numbers)
    selection["evaluated_pages"] = evaluated
    if any(number not in counts for number in evaluated):
        selection["reason"] = "missing_requested_pages"
        return selection
    sparse = [number for number in evaluated if counts[number] < NATIVE_PDF_MIN_TEXT_CHARACTERS]
    if policy in VISUAL_PAGE_POLICIES and len(sparse) < len(evaluated):
        try:
            visual = await asyncio.to_thread(_pdf_visual_pages, file_path, sparse) if sparse else []
        except Exception as exc:
            selection.update(reason="probe_failed", error_type=type(exc).__name__)
            return selection
        selection["visual_pages"] = visual
        selection["reason"] = "visual_page_without_text" if visual else "native_text_available"
        if visual and policy == NATIVE_PDF_FIRST_POLICY and len(_page_runs(evaluated, set(visual))) > MAX_SPLIT_RUNS:
            selection["split_fallback"] = "too_many_runs"
    elif sparse:
        selection["reason"] = "insufficient_native_text"
    else:
        selection["reason"] = "native_text_available"
    return selection


class TaskRoute(NamedTuple):
    role: str  # "whole", or "native" / "visual" for a run of a page split
    tier: str
    method: str
    pages: Optional[list]  # physical pages of a split run; None = the request's own pages


RUN_TASKS = {"native": ("flash", "auto"), "visual": ("standard", "ocr")}


def _task_routes(params, physical_format, selection):
    """What to submit: one task, or under v4 a page split, one task per run, in page order.

    A PDF with visual pages that have no text splits into maximal runs of consecutive native / visual pages. Flash's auto
    mode skips image-only pages and Standard's damages native formulas, so each kind gets its own tier; the routes are in
    page order, and the merged markdown is assembled in that order whatever order the tasks finish in.
    """
    tier, method = params["tier"], params["method"]
    if selection is None:
        return [TaskRoute("whole", tier, method, None)]
    policy, reason = params["source_policy"], selection["reason"]
    if reason == "native_text_available":
        return [TaskRoute("whole", "flash", "auto" if policy in VISUAL_PAGE_POLICIES else "txt", None)]
    if policy == NATIVE_PDF_FIRST_POLICY and reason == "visual_page_without_text" and "split_fallback" not in selection:
        runs = _page_runs(selection["evaluated_pages"], set(selection["visual_pages"]))
        return [TaskRoute(kind, *RUN_TASKS[kind], pages) for kind, pages in runs]
    if (policy != NATIVE_PDF_FIRST_POLICY_V1 and physical_format is not None
            and (physical_format.format == "pdf" or physical_format.mime_type.startswith("image/"))):
        method = "ocr"
    return [TaskRoute("whole", tier, method, None)]


def _join_distinct(values):
    return "+".join(dict.fromkeys(str(value) for value in values if value is not None)) or None


def _sum_counts(dicts):
    total = {}
    for item in dicts:
        for key, value in item.items():
            total[key] = total.get(key, 0) + value
    return total


def _block_order(block_id):
    return tuple(int(number) for number in block_id[1:].split("-b"))


def merge_segment_results(parts, routes, started):
    """One ParseResult for a page split; parts and routes are in page order.

    Pages merge by page_no (block ids are page-scoped). The segments are runs of consecutive pages in page order, so
    their markdowns, which have no page markers, concatenate in physical order. Per-task scalar engine fields (tiers,
    modes, task ids) are "+"-joined in segment order, counters are summed, and coverage is recomputed over the union;
    the per-segment detail is in engine["segments"].
    """
    pages = sorted((page for part in parts for page in part.pages), key=lambda page: page.page_no)
    if len({page.page_no for page in pages}) != len(pages):
        raise MinerUTaskApiError("Task segments returned overlapping pages")
    engines = [part.engine for part in parts]
    coverages = [engine["coverage"] for engine in engines]
    warnings = list(dict.fromkeys(warning for part in parts for warning in part.warnings))

    def agreed(key, default=None):
        values = [engine.get(key) for engine in engines]
        return values[0] if all(value == values[0] for value in values) else default

    reported = sorted({number for coverage in coverages for number in coverage["reported_pages"]})
    states = {key: value for coverage in coverages for key, value in coverage["page_states"].items()}
    expected = coverages[0]["expected_page_count"]
    if any(coverage["expected_page_count"] != expected for coverage in coverages):
        expected = None
    uninterpreted = sorted({number for coverage in coverages for number in coverage["uninterpreted_image_pages"]})
    inventory_complete = expected is not None and reported == list(range(1, expected + 1))
    complete = inventory_complete and all(value == "parsed" for value in states.values())
    durations = [engine["provider_duration_ms"] for engine in engines]
    required = [engine for engine in engines if engine["source_upload_required"]]
    engine = {
        **engines[0],
        "version": agreed("version"),
        "page_reference_kind": agreed("page_reference_kind", "unknown"),
        "tier": _join_distinct(e.get("tier") for e in engines),
        "observed_parse_mode": _join_distinct(e.get("observed_parse_mode") for e in engines),
        "submitted_tier": _join_distinct(e["submitted_tier"] for e in engines),
        "submitted_method": _join_distinct(e["submitted_method"] for e in engines),
        "effective_tier": _join_distinct(e["effective_tier"] for e in engines),
        "provider_task_id": _join_distinct(e["provider_task_id"] for e in engines),
        "provider_file_id": _join_distinct(e["provider_file_id"] for e in engines),
        "provider_parser_version": _join_distinct(e["provider_parser_version"] for e in engines),
        "provider_block_types": _sum_counts(e["provider_block_types"] for e in engines),
        "artifact_image_refs": {key: value for e in engines for key, value in e["artifact_image_refs"].items()},
        "provider_heading_levels": {key: value for e in engines for key, value in e["provider_heading_levels"].items()},
        "missing_geometry_blocks": sorted((b for e in engines for b in e["missing_geometry_blocks"]), key=_block_order),
        "image_placeholders": sorted((b for e in engines for b in e["image_placeholders"]), key=_block_order),
        "native_rows": {
            "version": NATIVE_ROWS_VERSION,
            "pages": sorted({page for e in engines for page in (e.get("native_rows") or {}).get("pages") or []}),
            "blocks": sum((e.get("native_rows") or {}).get("blocks") or 0 for e in engines),
        },
        "http_requests": _sum_counts(e["http_requests"] for e in engines),
        "upload_requests": sum(e["upload_requests"] for e in engines),
        "source_upload_required": bool(required),
        "source_upload_acknowledged": bool(required) and all(e["source_upload_acknowledged"] for e in required),
        "provider_duration_ms": sum(durations) if all(isinstance(d, (int, float)) for d in durations) else None,
        "task_wall_seconds": time.monotonic() - started,
        "coverage": {
            **coverages[0],
            "status": "complete" if complete else "incomplete",
            "reason": "all_source_pages_represented" if complete else (
                "uninterpreted_visual_content" if uninterpreted else "provider_coverage_not_proven"),
            "page_inventory_complete": inventory_complete,
            "uninterpreted_image_pages": uninterpreted,
            "expected_page_count": expected, "reported_pages": reported,
            "observed_page_numbers": sorted({n for c in coverages for n in c["observed_page_numbers"]}),
            "page_states": dict(sorted(states.items(), key=lambda item: int(item[0]))),
        },
        "segments": [{
            "role": route.role, "page_ranges": compact_page_ranges(route.pages), "pages": len(route.pages),
            "submitted_tier": e["submitted_tier"], "submitted_method": e["submitted_method"],
            "effective_tier": e["effective_tier"], "observed_parse_mode": e.get("observed_parse_mode"),
            "provider_task_id": e["provider_task_id"], "provider_file_id": e["provider_file_id"],
            "provider_duration_ms": e["provider_duration_ms"], "task_wall_seconds": e["task_wall_seconds"],
        } for route, e in zip(routes, engines)],
    }
    return ParseResult(pages=pages, markdown="\n\n".join(part.markdown for part in parts if part.markdown),
                       warnings=warnings, engine=engine)


def extract_task_zip(data, directory):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 5000 or sum(i.file_size for i in entries) > MAX_UNPACKED_BYTES:
                raise MinerUTaskApiError("Task output archive exceeds limits")
            if len({i.filename for i in entries}) != len(entries):
                raise MinerUTaskApiError("Duplicate task output archive member")
            root = Path(directory).resolve()
            for entry in entries:
                target = (root / entry.filename).resolve()
                if (not target.is_relative_to(root) or "\\" in entry.filename or
                        stat.S_ISLNK(entry.external_attr >> 16)):
                    raise MinerUTaskApiError("Unsafe task output archive path")
            archive.extractall(root)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise MinerUTaskApiError("Invalid task output ZIP") from exc


class MinerUTaskApiAdapter(ParserAdapter):
    name = BACKEND

    def __init__(self, *, api_key=None, base_url=None, transport=None):
        self._key = settings.MINERU_TASK_API_KEY if api_key is None else api_key
        self._base = (settings.MINERU_TASK_BASE_URL if base_url is None else base_url).rstrip("/")
        self._transport = transport
        parsed = urlsplit(self._base)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or
                parsed.password or parsed.query or parsed.fragment):
            raise MinerUTaskApiError("Configure a valid task service base URL without credentials")
        self._origin = (parsed.scheme, parsed.hostname, parsed.port)

    def _url(self, value):
        if not isinstance(value, str) or not value:
            raise MinerUTaskApiError("Provider did not return a usable URL")
        url = urljoin(self._base + "/", value)
        p = urlsplit(url)
        if (p.scheme, p.hostname, p.port) != self._origin or p.username or p.password or p.fragment:
            raise MinerUTaskApiError("Task service returned a different origin; refusing credential or document forwarding")
        return url

    async def parse(self, file_path, params=None):
        params = effective_task_params(params)
        if params.get("task_service_origin") and params["task_service_origin"] != self._base:
            raise MinerUTaskApiError("Frozen task service identity differs from configured backend")
        requested = _selected_pages(params.get("page_ranges"))
        if not self._key:
            raise MinerUTaskApiError("MINERU_TASK_API_KEY is not configured")
        if not os.path.isfile(file_path):
            raise MinerUTaskApiError("Task input file does not exist")
        content = await asyncio.to_thread(Path(file_path).read_bytes)
        source_hash = hashlib.sha256(content).hexdigest()
        physical_format = resolve_physical_format(file_path, content)
        base_timeout = float(params.get("timeout_seconds", settings.MINERU_PARSE_TIMEOUT_SECONDS))
        poll = float(params.get("poll_interval_seconds", settings.MINERU_POLL_INTERVAL_SECONDS))
        if not math.isfinite(base_timeout) or base_timeout <= 0 or not math.isfinite(poll) or poll < 0:
            raise MinerUTaskApiError("Invalid task timeout or polling interval")
        timeout = task_timeout_seconds(base_timeout, await _task_page_count(file_path, physical_format, requested))
        started = time.monotonic()
        source_selection = None
        if params.get("source_policy"):
            source_selection = await self._probe_source(
                file_path, physical_format, requested, params["source_policy"], source_hash, timeout)
        routes = _task_routes(params, physical_format, source_selection)
        if len(routes) == 1:
            return await self._run_task(file_path, content, source_hash, physical_format, params, routes[0],
                                        source_selection, timeout, poll, started)
        # Page split: every segment is a complete task with its own page-scaled timeout and the same
        # integrity checks, submitted together and merged in page order whatever finishes first. Any
        # failure fails the whole parse, cancels the other segments' tasks and returns no partial result.
        tasks = [asyncio.create_task(self._run_task(
            file_path, content, source_hash, physical_format, params, route, source_selection,
            task_timeout_seconds(base_timeout, len(route.pages)), poll, time.monotonic()))
            for route in routes]
        try:
            parts = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return merge_segment_results(parts, routes, started)

    async def _probe_source(self, file_path, physical_format, requested, policy, source_hash, timeout):
        try:
            async with asyncio.timeout(timeout):
                selection = await _native_pdf_first_selection(file_path, physical_format, requested, policy)
                if selection["probe_attempted"]:
                    probe_hash = await asyncio.to_thread(lambda: hashlib.sha256(Path(file_path).read_bytes()).hexdigest())
                    if probe_hash != source_hash:
                        raise MinerUTaskApiError("Source document changed during native text probing")
                return selection
        except TimeoutError as exc:
            raise MinerUTaskApiError("MinerU task deadline exceeded while probing the source; no task was submitted") from exc

    async def _run_task(self, file_path, content, source_hash, physical_format, params, route, source_selection,
                        timeout, poll, started):
        native_office = physical_format is not None and physical_format.format in NATIVE_DOCUMENT_FORMATS
        submitted_tier, submitted_method = route.tier, route.method
        requested = route.pages if route.pages is not None else _selected_pages(params.get("page_ranges"))
        page_range = compact_page_ranges(route.pages) if route.pages is not None else params.get("page_ranges")
        task_id, file_id = None, None
        counts = {"create": 0, "upload": 0, "poll": 0, "download": 0}
        uploaded = False
        async with httpx.AsyncClient(transport=self._transport, timeout=min(timeout, 30), follow_redirects=False) as client:
            headers = {"Authorization": f"Bearer {self._key}"}

            async def request(method, url, phase, **kwargs):
                counts[phase] += 1
                response = await client.request(method, self._url(url), headers={**headers, **kwargs.pop("headers", {})}, **kwargs)
                if response.status_code >= 300:
                    # Do not embed provider bodies/URLs: either can contain secrets.
                    raise MinerUTaskApiError(f"MinerU task {phase} HTTP {response.status_code}")
                return response

            def payload(response):
                try:
                    value = response.json()
                except ValueError as exc:
                    raise MinerUTaskApiError("Task response is not JSON") from exc
                if not isinstance(value, dict):
                    raise MinerUTaskApiError("Invalid task response structure")
                return value

            async def get_task():
                for attempt in range(3):
                    try:
                        value = payload(await request("GET", f"v1/tasks/{task_id}", "poll"))
                        if value.get("task_id") != task_id or value.get("status") not in STATES:
                            raise MinerUTaskApiError("Task identity or state mismatch")
                        return value
                    except httpx.TransportError:
                        if attempt == 2:
                            raise
                        await asyncio.sleep(min(poll, 0.25))

            def file_entry(value):
                files = value.get("files")
                if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], dict):
                    raise MinerUTaskApiError("Expected one task file")
                entry = files[0]
                if not isinstance(entry.get("file_id"), str) or not entry["file_id"] or (file_id is not None and entry["file_id"] != file_id):
                    raise MinerUTaskApiError("Task file identity mismatch")
                return entry

            try:
                async with asyncio.timeout(timeout):
                    effective_tier = "flash" if native_office else submitted_tier
                    body = {"tier": submitted_tier, "ocr_mode": submitted_method, "output_formats": ["default"],
                        "files": [{"file_name": Path(file_path).name, "bytes": len(content), "sha256sum": source_hash}]}
                    if requested is not None:
                        body["page_range"] = page_range
                    # No automatic retry: a lost creation response has uncertain outcome.
                    task = payload(await request("POST", "v1/tasks", "create", json=body))
                    task_id = task.get("task_id")
                    if not isinstance(task_id, str) or not task_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in task_id):
                        raise MinerUTaskApiError("Invalid provider task ID")
                    entry = file_entry(task)
                    file_id = entry["file_id"]
                    upload = entry.get("upload")
                    if upload is not None:
                        if not isinstance(upload, dict) or not isinstance(upload.get("headers", {}), dict):
                            raise MinerUTaskApiError("Invalid task upload descriptor")
                        # A disconnected PUT may already have committed. Query the SAME task.
                        for attempt in range(2):
                            try:
                                await request("PUT", upload.get("url"), "upload", content=content,
                                    headers={"Content-Type": "application/octet-stream", **upload.get("headers", {})})
                                uploaded = True
                                break
                            except httpx.TransportError:
                                task = await get_task()
                                entry = file_entry(task)
                                if entry.get("status") != "waiting-file":
                                    break
                                if attempt == 1:
                                    raise
                    task = await get_task()
                    waiting_since = time.monotonic()
                    while task["status"] not in TERMINAL:
                        if task["status"] == "waiting-file" and entry.get("upload") is None:
                            raise MinerUTaskApiError("Task is waiting for input without an upload link")
                        await asyncio.sleep(next_poll_delay(time.monotonic() - waiting_since, poll))
                        task = await get_task()
                    entry = file_entry(task)
                    if task["status"] != "completed" or entry.get("status") != "completed":
                        raise MinerUTaskApiError(f"MinerU task ended with {task['status']}")
                    output_url = self._url(entry.get("result_url"))
                    data = None
                    for attempt in range(3):
                        try:
                            counts["download"] += 1
                            async with client.stream("GET", output_url, headers=headers) as response:
                                if response.status_code != 200:
                                    raise MinerUTaskApiError(f"MinerU task download HTTP {response.status_code}")
                                chunks, size = [], 0
                                async for chunk in response.aiter_bytes():
                                    size += len(chunk)
                                    if size > MAX_ZIP_BYTES:
                                        raise MinerUTaskApiError("Task ZIP download exceeds limits")
                                    chunks.append(chunk)
                                data = b"".join(chunks)
                            break
                        except httpx.TransportError:
                            if attempt == 2:
                                raise
                    with tempfile.TemporaryDirectory(prefix="neoflow-task-output-") as work:
                        extract_task_zip(data, work)
                        native_text_confirmed = (
                            physical_format is not None and physical_format.format == "pdf"
                            and submitted_tier == "flash" and submitted_method in {"auto", "txt"}
                        )
                        # In a thread: it may read the source PDF and wait for the process-wide pdfium lock.
                        result = await asyncio.to_thread(
                            normalize_task_output, work, requested_pages=requested,
                            native_text_confirmed=native_text_confirmed,
                            source_pdf=file_path if native_text_confirmed else None,
                        )
                    provider_suffix = result.engine.get("provider_file_suffix")
                    image_pdf_representation = (
                        physical_format is not None and physical_format.mime_type.startswith("image/")
                        and isinstance(provider_suffix, str) and provider_suffix.lower() == "pdf"
                    )
                    if physical_format is not None and provider_suffix is not None:
                        # 文本类（csv/tsv/txt）内容互不区分：provider 回报文本类任一后缀都算一致。
                        allowed_suffixes = (
                            TEXT_FORMAT_EXTENSIONS if physical_format.family == TEXT_FAMILY
                            else physical_format.extensions
                        )
                        if not image_pdf_representation and (
                            not isinstance(provider_suffix, str)
                            or f".{provider_suffix.lower()}" not in allowed_suffixes
                        ):
                            raise MinerUTaskApiError("Provider format differs from source content")
                    if image_pdf_representation:
                        result.engine["provider_format_conversion"] = "image_to_pdf"
                    observed_tiers = [result.engine.get("tier"), (entry.get("parse") or {}).get("tier")]
                    if native_office and submitted_tier != effective_tier:
                        if provider_suffix is None:
                            raise MinerUTaskApiError("Provider did not report native source format")
                        if all(tier is None for tier in observed_tiers):
                            raise MinerUTaskApiError("Provider did not report native effective tier")
                    if source_selection is not None and all(tier is None for tier in observed_tiers):
                        raise MinerUTaskApiError("Provider did not report effective tier")
                    if any(tier is not None and tier != effective_tier for tier in observed_tiers):
                        raise MinerUTaskApiError("Provider tier differs from effective tier for source format")
                    observed_mode = result.engine.get("observed_parse_mode")
                    if source_selection is not None and submitted_tier == "flash" and observed_mode is None:
                        raise MinerUTaskApiError("Provider did not report native text mode")
                    if source_selection is not None and submitted_method == "ocr" and observed_mode is None:
                        raise MinerUTaskApiError("Provider did not report OCR mode")
                    if submitted_method != "auto" and observed_mode is not None and observed_mode != submitted_method:
                        raise MinerUTaskApiError("Provider parse mode differs from explicit OCR mode")
                    after_hash = await asyncio.to_thread(lambda: hashlib.sha256(Path(file_path).read_bytes()).hexdigest())
                    if after_hash != source_hash:
                        raise MinerUTaskApiError("Source document changed during task parsing")
                    result.engine.update({"source_document_hash": source_hash,
                        "source_physical_format": physical_format.format if physical_format is not None else None,
                        "provider_task_id": task_id,
                        "provider_file_id": file_id, "task_api_profile_version": 2 if source_selection is not None else 1,
                        "requested_tier": params["tier"], "submitted_tier": submitted_tier,
                        "effective_tier": effective_tier, "method": params["method"],
                        "requested_method": params["method"], "submitted_method": submitted_method,
                        "unsupported_legacy_options": [k for k in ("language", "enable_formula", "enable_table", "extra_formats", "effort") if k in params],
                        "service_origin": self._base, "source_upload_required": upload is not None,
                        "source_upload_acknowledged": uploaded,
                        "upload_requests": counts["upload"], "http_requests": counts,
                        "provider_duration_ms": (entry.get("parse") or {}).get("duration_ms"),
                        "provider_parser_version": (entry.get("parse") or {}).get("parser_version"),
                        "task_wall_seconds": time.monotonic() - started})
                    if source_selection is not None:
                        result.engine.update(source_policy=params["source_policy"], source_selection=source_selection)
                    return result
            except (asyncio.CancelledError, TimeoutError) as control_error:
                if task_id:
                    try:
                        async with asyncio.timeout(1):
                            await client.post(self._url(f"v1/tasks/{task_id}/cancel"), headers=headers)
                    except (Exception, asyncio.CancelledError):
                        pass
                if isinstance(control_error, asyncio.CancelledError):
                    raise
                raise MinerUTaskApiError("MinerU task deadline exceeded; cancellation attempted; do not blindly resubmit") from control_error
            except httpx.TransportError as exc:
                # Keep transport failure out of the outer whole-parser retry loop.
                raise MinerUTaskApiError(f"Task transport failed (provider_task_id={task_id or 'unknown'}); outcome may be uncertain; do not blindly resubmit") from exc
            except OSError as exc:
                if task_id:
                    raise MinerUTaskApiError(f"Local IO failed after provider submission (provider_task_id={task_id}); do not resubmit") from exc
                raise
