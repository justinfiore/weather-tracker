"""One daily collection, with per-source retries and safe operator output."""

import argparse
from datetime import datetime
import json
import multiprocessing
import os
import random
import shutil
import signal
import sys
import time

from googleapiclient.discovery import build
from playwright.sync_api import sync_playwright

from weather_tracker import auth
from weather_tracker.evidence import Evidence
from weather_tracker.readings import EASTERN, Reading, Targets
from weather_tracker.sheets import SheetError, update_sheet
from weather_tracker.sources import ParseError, URLS, collect_source


COLLECTION_TIMEOUT = 180
CAPTURE_TIMEOUT = 45


def collect_all(context, targets, *, sleep=time.sleep, jitter=random.random, evidence=None, sources=None, progress=None):
    results = []
    for source in URLS if sources is None else sources:
        result = Reading(source, targets.observed_at, {}, "Source unavailable")
        parse_failures = 0
        for attempt in range(3):
            if progress is not None:
                progress("collecting", None)
            candidate = None
            observed_at = None
            page = context.new_page()
            page.set_default_timeout(60000)
            try:
                candidate = collect_source(page, source, targets)
                if candidate.available:
                    observed_at = datetime.now(EASTERN)
                if candidate.available and not result.available:
                    result.observed_at = observed_at
                # Retain partial success if a later retry fails completely.
                result.days.update({day: value for day, value in candidate.days.items() if value.available})
                result.error = candidate.error
                if not result.error:
                    break
                parse_failures += 1
            except ParseError as error:
                result.error = str(error)
                parse_failures += 1
            except Exception:
                # Provider/transport exceptions may include URLs or credentials.
                result.error = "Page unavailable or did not finish rendering"
            finally:
                if progress is not None:
                    # Hand readings to the parent before any screenshot or cleanup
                    # operation can become stuck in the browser driver.
                    progress("capturing", result)
                try:
                    if evidence is not None:
                        try:
                            evidence.record(page, source, attempt + 1, candidate, observed_at, result.error)
                        except Exception:
                            print(f"{source}: warning — could not save screenshot evidence", flush=True)
                finally:
                    page.close()
            if parse_failures >= 2 or attempt == 2:
                break
            sleep((2, 8)[attempt] + jitter())
        if progress is None:
            status = "partial" if result.available and result.error else "ok" if result.available else "failed"
            print(f"{source}: {status}" + (f" — {result.error}" if result.error else ""), flush=True)
            if evidence is not None:
                evidence.finish_source(result)
        results.append(result)
    if evidence is not None and progress is None:
        print(f"Screenshot evidence: {evidence.path / 'README.md'}")
    return results


def _source_worker(connection, source, targets, headed, evidence):
    # A separate process group lets the watchdog also stop Chrome and its driver.
    os.setsid()
    try:
        with sync_playwright() as p:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            browser = p.chromium.launch(executable_path=chrome, headless=not headed)
            try:
                with browser.new_context(locale="en-US", timezone_id="America/New_York", viewport={"width": 1280, "height": 720}, device_scale_factor=2) as context:
                    results = collect_all(context, targets, evidence=evidence, sources=[source],
                                          progress=lambda phase, reading: connection.send((phase, reading)))
            finally:
                browser.close()
        connection.send(("done", results[0]))
    except Exception:
        # Browser exceptions can contain provider details; keep operator output safe.
        connection.send(("failed", None))
    finally:
        connection.close()


def _collect_isolated(targets, *, headed, evidence):
    processes = multiprocessing.get_context("spawn")
    results = []
    for source in URLS:
        result = Reading(source, targets.observed_at, {}, "Source unavailable")
        receiver, sender = processes.Pipe(duplex=False)
        worker = processes.Process(target=_source_worker, args=(sender, source, targets, headed, evidence))
        worker.start()
        sender.close()
        phase, timeout = "collecting", COLLECTION_TIMEOUT
        warning = None
        try:
            while receiver.poll(timeout):
                try:
                    event, reading = receiver.recv()
                except EOFError:
                    warning = "Browser worker stopped before completing"
                    break
                if event == "failed":
                    warning = "Browser worker failed before completing"
                    break
                phase = event
                if reading is not None:
                    result = reading
                if phase == "done":
                    break
                timeout = CAPTURE_TIMEOUT if phase == "capturing" else COLLECTION_TIMEOUT
            else:
                warning = (f"Screenshot capture or browser cleanup exceeded {CAPTURE_TIMEOUT} seconds"
                           if phase == "capturing" else f"Source collection exceeded {COLLECTION_TIMEOUT} seconds")
        finally:
            receiver.close()
            worker.join(timeout=1)
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if worker.is_alive():
                worker.kill()
            worker.join()
        if warning:
            print(f"{source}: warning — {warning}; continuing with saved readings", flush=True)
            if phase != "capturing":
                result.error = warning
        if evidence is not None:
            try:
                manifest = evidence.path / "manifest.json"
                if manifest.exists():
                    evidence.data = json.loads(manifest.read_text())
                entry = evidence.data["sources"].setdefault(source, {"attempts": [], "selected_attempts": {}})
                if warning and entry["attempts"]:
                    entry["attempts"][-1]["capture_errors"].append(warning)
                evidence.finish_source(result)
            except Exception:
                print(f"{source}: warning — could not save screenshot index", flush=True)
        status = "partial" if result.available and result.error else "ok" if result.available else "failed"
        print(f"{source}: {status}" + (f" — {result.error}" if result.error else ""), flush=True)
        results.append(result)
    if evidence is not None:
        print(f"Screenshot evidence: {evidence.path / 'README.md'}", flush=True)
    return results


def collect(*, headed=False):
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    tab = os.environ.get("GOOGLE_SHEET_TAB", "Daily")
    if not sheet_id:
        raise SheetError("GOOGLE_SHEET_ID is required")
    credentials = auth.credentials()
    targets = Targets(datetime.now(EASTERN))
    try:
        evidence = Evidence(targets)
    except OSError:
        evidence = None
        print("Warning — could not create screenshot directory; collecting without screenshots", flush=True)
    results = _collect_isolated(targets, headed=headed, evidence=evidence)
    if not any(result.available for result in results):
        print("No rows written: every source failed", file=sys.stderr)
        return 1
    with build("sheets", "v4", credentials=credentials, cache_discovery=False) as service:
        changed = update_sheet(service.spreadsheets(), sheet_id, tab, targets, results)
    print("Date rows created or updated: " + ", ".join(changed) if changed else "No changes: all collected values already present")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect Pittsburgh forecasts and previous-day actuals into Google Sheets")
    commands = parser.add_subparsers(dest="command", required=True)
    collection = commands.add_parser("collect", help="Collect today's Eastern-date readings and fill blank sheet cells")
    collection.add_argument("--headed", action="store_true", help="Use visible Chrome; requires a graphical display")
    commands.add_parser("auth", help="Authorize the sheet owner with the Sheets-only OAuth scope")
    args = parser.parse_args(argv)
    try:
        if args.command == "auth":
            path = auth.authorize()
            print(f"Refresh token saved securely to {path}; import as project secret SHEETS_REFRESH_TOKEN, then delete the file")
            return 0
        return collect(headed=args.headed)
    except (auth.AuthError, SheetError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        print("Collection failed; check browser installation and Sheets configuration", file=sys.stderr)
        return 1
