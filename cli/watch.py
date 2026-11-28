"""Subcommand: watch directories for scanned PDFs and process them."""

import glob
import os
import shutil
import subprocess
import sys
import threading
import time

from config import load_config, get_watch_sections, check_dependencies, has_rename_config
from modules.ocr import ocr_file
from modules.multipage import reverse_pdf, interleave_pdfs
from modules.rename import rename_pdf, resolve_target

MULTI_TIMEOUT = 300  # 5 minutes

# --- Logging helpers ---

def log(msg, name="scanflow"):
    """Print a timestamped log message."""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [{name}] {msg}", flush=True)


def log_err(msg, name="scanflow"):
    """Print a timestamped error message."""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [{name}] ERROR: {msg}", file=sys.stderr, flush=True)


def log_ok(msg, name="scanflow"):
    """Print a timestamped success message."""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] [{name}] OK: {msg}", flush=True)


# --- Processing ---

def move_to_failed(path, failed_dir, reason, watcher_name):
    """Move a file that could not be processed into failed_dir (never delete a scan)."""
    try:
        os.makedirs(failed_dir, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(path))
        target = resolve_target(failed_dir, stem) if ext.lower() == ".pdf" else os.path.join(failed_dir, os.path.basename(path))
        shutil.move(path, target)
        log_err(f"{reason} -> moved to {target}", watcher_name)
        return target
    except Exception as e:
        log_err(f"{reason}; could not move {path} to {failed_dir}: {e}", watcher_name)
        return path


def deliver(pdf_path, output_dir, failed_dir, watcher_name):
    """Move a finished PDF from the work dir into output_dir, so it only ever appears there complete.

    On the same filesystem this is a single rename. Otherwise the file is copied to a hidden
    temporary name in output_dir and then renamed into place. A name clash gets -2, -3, ...
    appended. On failure the PDF goes to failed_dir.
    """
    name = os.path.basename(pdf_path)
    tmp = os.path.join(output_dir, f".{name}.scanflow-tmp")
    try:
        target = resolve_target(output_dir, os.path.splitext(name)[0])
        if os.stat(pdf_path).st_dev == os.stat(output_dir).st_dev:
            os.replace(pdf_path, target)
        else:
            shutil.copy2(pdf_path, tmp)
            os.replace(tmp, target)
            os.remove(pdf_path)
    except Exception as e:
        if os.path.exists(tmp):
            os.remove(tmp)
        return move_to_failed(pdf_path, failed_dir, f"Could not move to output ({e})", watcher_name)
    log_ok(f"Saved -> {target}", watcher_name)
    return target


def timestamp():
    """Generate a YYYYMMDD-HHMMSS timestamp."""
    return time.strftime("%Y%m%d-%H%M%S")


def finish(pdf_path, w, config, do_rename, watcher_name):
    """Optional AI rename in the work dir, then deliver to output."""
    if do_rename:
        result = rename_pdf(pdf_path, config)
        if result and result != pdf_path:
            log_ok(f"Renamed -> {os.path.basename(result)}", watcher_name)
            pdf_path = result
        elif result is None:
            log_err("Rename failed, delivering with timestamp name", watcher_name)
    deliver(pdf_path, w["output_dir"], w["failed_dir"], watcher_name)


def process_single(incoming_file, w, config, do_rename, watcher_name):
    """Process a single-page PDF: OCR in the work dir, optional rename, then move to output."""
    basename = os.path.basename(incoming_file)
    if os.path.getsize(incoming_file) == 0:
        move_to_failed(incoming_file, w["failed_dir"], f"Empty file {basename}", watcher_name)
        return
    output_file = os.path.join(w["work_dir"], f"{timestamp()}.pdf")
    log(f"Processing: {basename}", watcher_name)
    try:
        ocr_file(incoming_file, output_file)
    except Exception as e:
        if os.path.exists(output_file):
            os.remove(output_file)
        move_to_failed(incoming_file, w["failed_dir"], f"OCR failed for {basename}: {e}", watcher_name)
        return
    os.remove(incoming_file)
    log_ok(f"OCR -> {os.path.basename(output_file)}", watcher_name)
    finish(output_file, w, config, do_rename, watcher_name)


def process_multi(odd_file, even_file, w, config, do_rename, watcher_name):
    """Process a duplex pair: reverse the even pages, interleave, OCR, optional rename, then move to output."""
    ts = timestamp()
    work = w["work_dir"]
    reversed_file = os.path.join(work, f"scanflow_reversed_{ts}.pdf")
    combined_file = os.path.join(work, f"scanflow_combined_{ts}.pdf")
    output_file = os.path.join(work, f"{ts}.pdf")

    log(f"Processing pair: {os.path.basename(odd_file)} + {os.path.basename(even_file)}", watcher_name)
    for f in (odd_file, even_file):
        if os.path.getsize(f) == 0:
            move_to_failed(odd_file, w["failed_dir"], "Empty file in duplex pair", watcher_name)
            move_to_failed(even_file, w["failed_dir"], "Empty file in duplex pair", watcher_name)
            return
    try:
        reverse_pdf(even_file, reversed_file)
        interleave_pdfs(odd_file, reversed_file, combined_file)
    except Exception as e:
        for f in (reversed_file, combined_file):
            if os.path.exists(f):
                os.remove(f)
        move_to_failed(odd_file, w["failed_dir"], f"Combine failed: {e}", watcher_name)
        move_to_failed(even_file, w["failed_dir"], "Combine failed (second half)", watcher_name)
        return

    os.remove(odd_file)
    os.remove(even_file)
    os.remove(reversed_file)

    log("Running OCR on combined file...", watcher_name)
    try:
        ocr_file(combined_file, output_file)
    except Exception as e:
        if os.path.exists(output_file):
            os.remove(output_file)
        move_to_failed(combined_file, w["failed_dir"], f"OCR failed for combined file: {e}", watcher_name)
        return

    os.remove(combined_file)
    log_ok(f"OCR -> {os.path.basename(output_file)}", watcher_name)
    finish(output_file, w, config, do_rename, watcher_name)


# --- Watchers ---

def prepare_dirs(w, steps):
    """Check input/output folders exist and create work/failed. Returns a list of problems."""
    problems = []
    required = ["single_dir", "output_dir"]
    if "multipage" in steps:
        required.append("multi_dir")
    for key in required:
        if not os.path.isdir(w[key]):
            problems.append(f"{key}={w[key]} does not exist")
    for key in ("work_dir", "failed_dir"):
        try:
            os.makedirs(w[key], exist_ok=True)
        except OSError as e:
            problems.append(f"cannot create {key}={w[key]}: {e}")
    return problems


def recover_work_dir(w, watcher_name):
    """Files left in the work dir from an interrupted run go to failed, so nothing is lost silently."""
    for f in glob.glob(os.path.join(w["work_dir"], "*")):
        if os.path.isfile(f):
            move_to_failed(f, w["failed_dir"], f"Left over from an interrupted run: {os.path.basename(f)}", watcher_name)


def watch_single(w, config, do_rename, watcher_name):
    """Watch the single folder for one-sided scans using inotifywait."""
    watch_dir = w["single_dir"]
    log(f"Watching: {watch_dir}", watcher_name)
    proc = subprocess.Popen(
        ["inotifywait", "-m", "-e", "close_write", "-e", "moved_to", "--format", "%f", watch_dir],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for line in proc.stdout:
        filename = line.strip()
        if not filename.lower().endswith(".pdf"):
            continue
        time.sleep(1)
        filepath = os.path.join(watch_dir, filename)
        if os.path.exists(filepath):
            process_single(filepath, w, config, do_rename, watcher_name)
    stderr = proc.stderr.read()
    raise RuntimeError(f"inotifywait exited: {stderr.strip()}")


def try_process_multi(w, config, do_rename, lock, watcher_name):
    """Try to pair and process PDFs from the multi folder (thread-safe)."""
    with lock:
        pdfs = sorted(glob.glob(os.path.join(w["multi_dir"], "*.pdf")), key=os.path.getmtime)
        if len(pdfs) >= 2 and os.path.exists(pdfs[0]) and os.path.exists(pdfs[1]):
            process_multi(pdfs[0], pdfs[1], w, config, do_rename, watcher_name)


def watch_multi(w, config, do_rename, lock, watcher_name):
    """Watch the multi folder for duplex pairs using inotifywait."""
    watch_dir = w["multi_dir"]
    log(f"Watching: {watch_dir}", watcher_name)
    proc = subprocess.Popen(
        ["inotifywait", "-m", "-e", "close_write", "-e", "moved_to", "--format", "%f", watch_dir],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for line in proc.stdout:
        filename = line.strip()
        if not filename.lower().endswith(".pdf"):
            continue
        time.sleep(1)
        try_process_multi(w, config, do_rename, lock, watcher_name)
    stderr = proc.stderr.read()
    raise RuntimeError(f"inotifywait exited: {stderr.strip()}")


def watch_orphans(w, timeout, lock, watcher_name):
    """A lone half of a duplex scan that waited longer than timeout goes to failed (it is not deleted)."""
    while True:
        time.sleep(60)
        with lock:
            pdfs = glob.glob(os.path.join(w["multi_dir"], "*.pdf"))
            if len(pdfs) == 1 and os.path.exists(pdfs[0]):
                age = time.time() - os.path.getmtime(pdfs[0])
                if age >= timeout:
                    move_to_failed(pdfs[0], w["failed_dir"],
                                   f"No second half after {int(age)}s for {os.path.basename(pdfs[0])}", watcher_name)


# --- Startup ---

def start_watchers(watches, config, steps):
    """Start watcher threads for all configured directory sets."""
    do_rename = "rename" in steps
    do_multipage = "multipage" in steps
    threads = []
    for w in watches:
        name = w["name"]

        problems = prepare_dirs(w, steps)
        if problems:
            for p in problems:
                log_err(f"[{name}] {p}")
            log_err(f"[{name}] Skipping this watch set")
            continue

        log(f"[{name}] input  = {w['input']}")
        log(f"[{name}] single = {w['single_dir']}")
        if do_multipage:
            log(f"[{name}] multi  = {w['multi_dir']}")
        log(f"[{name}] work   = {w['work_dir']}")
        log(f"[{name}] failed = {w['failed_dir']}")
        log(f"[{name}] output = {w['output_dir']}")
        recover_work_dir(w, name)

        t1 = threading.Thread(target=watch_single, args=(w, config, do_rename, f"{name}/single"),
                              name=f"{name}-single", daemon=True)
        t1.start()
        threads.append(t1)

        if do_multipage:
            lock = threading.Lock()
            t2 = threading.Thread(target=watch_multi, args=(w, config, do_rename, lock, f"{name}/multi"),
                                  name=f"{name}-multi", daemon=True)
            t3 = threading.Thread(target=watch_orphans, args=(w, MULTI_TIMEOUT, lock, f"{name}/orphan"),
                                  name=f"{name}-orphans", daemon=True)
            t2.start()
            t3.start()
            threads.extend([t2, t3])

    return threads


def cleanup_temp():
    """Remove temp files from previous runs."""
    for f in glob.glob("/tmp/scanflow_*.pdf"):
        os.remove(f)


def setup_parser(subparsers):
    """Register the 'watch' subcommand."""
    p = subparsers.add_parser("watch", help="Watch directories for scanned PDFs and process them")
    p.add_argument("--config", default=None,
                    help="Path to config file")
    p.add_argument("--rename", action="store_true",
                    help="Enable AI rename after OCR")
    p.add_argument("--no-multipage", action="store_true",
                    help="Disable duplex/multipage watcher")
    p.set_defaults(func=main)


def main(args):
    """Run the watch daemon."""
    print("scanflow watch starting...")
    print()

    steps = {"ocr"}
    if not args.no_multipage:
        steps.add("multipage")
    if args.rename:
        steps.add("rename")

    check_dependencies()
    config = load_config(args.config)

    if "rename" in steps and not has_rename_config(config):
        print("Error: --rename requires AI provider config (provider + API key)", file=sys.stderr)
        sys.exit(1)

    watches = get_watch_sections(config)
    if not watches:
        print("Error: No [watch:*] sections found in config", file=sys.stderr)
        sys.exit(1)

    log(f"Steps: {', '.join(sorted(steps))}")
    log(f"Directory sets: {len(watches)}")
    print()

    cleanup_temp()

    threads = start_watchers(watches, config, steps)

    if not threads:
        log_err("No watchers started (all directory sets had errors)")
        sys.exit(1)

    print()
    log("Ready. Waiting for files...")
    print()

    # Wait for any thread to die
    while True:
        for t in threads:
            if not t.is_alive():
                log_err(f"Watcher thread '{t.name}' died unexpectedly")
                sys.exit(1)
        time.sleep(5)
