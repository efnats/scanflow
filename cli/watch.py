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
from modules import notify

MULTI_TIMEOUT = 300  # 5 minutes

# Scanners often write a PDF in several bursts over SMB (open, write, close, reopen, append), so a
# close_write event does not mean the file is finished. Every event is answered with one look at the
# file: a PDF with its trailer is processed at once, anything else is left alone until the scanner's
# next close_write. Nothing waits in a loop. A slow sweep catches what events cannot.
SWEEP_INTERVAL = 60        # seconds between sweeps
INCOMPLETE_TIMEOUT = 600   # an unfinished PDF untouched for this long goes to failed/
MISSED_AFTER = 60          # a finished PDF still lying around after this long is processed by the sweep
SWEEP_MAX_AGE = 86400      # the sweep never touches files older than this: old leftovers are not its business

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
        notify.send(f"scanflow: scan failed ({watcher_name})", f"{reason}\nFile kept in {target}")
        return target
    except Exception as e:
        log_err(f"{reason}; could not move {path} to {failed_dir}: {e}", watcher_name)
        notify.send(f"scanflow: scan failed ({watcher_name})", f"{reason}\nCould not move {path} to {failed_dir}: {e}")
        return path


def pdf_is_complete(path):
    """A finished PDF ends with its trailer: 'startxref' followed by '%%EOF' close to the end of the file."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 2048))
            tail = f.read()
    except OSError:
        return False
    return b"startxref" in tail and b"%%EOF" in tail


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


def handle_single(filepath, w, config, do_rename, lock, watcher_name):
    """Process a one-sided scan if it is a finished PDF; otherwise leave it for the next event."""
    with lock:
        if not os.path.exists(filepath):
            return  # already processed: a scan written in bursts raises several events
        if not pdf_is_complete(filepath):
            log(f"{os.path.basename(filepath)} is not a complete PDF yet ({os.path.getsize(filepath)} bytes), "
                "waiting for the scanner", watcher_name)
            return
        process_single(filepath, w, config, do_rename, watcher_name)


def watch_single(w, config, do_rename, lock, watcher_name):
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
        handle_single(os.path.join(watch_dir, filename), w, config, do_rename, lock, watcher_name)
    stderr = proc.stderr.read()
    raise RuntimeError(f"inotifywait exited: {stderr.strip()}")


def try_process_multi(w, config, do_rename, lock, watcher_name):
    """Try to pair and process PDFs from the multi folder (thread-safe)."""
    with lock:
        pdfs = sorted(glob.glob(os.path.join(w["multi_dir"], "*.pdf")), key=os.path.getmtime)
        # Both halves must be finished PDFs; if one is not, its next close_write brings us back here
        if len(pdfs) >= 2 and pdf_is_complete(pdfs[0]) and pdf_is_complete(pdfs[1]):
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
        try_process_multi(w, config, do_rename, lock, watcher_name)
    stderr = proc.stderr.read()
    raise RuntimeError(f"inotifywait exited: {stderr.strip()}")


def sweep_once(w, config, do_rename, do_multipage, lock, watcher_name, now=None):
    """One sweep over a watch set: what the events could not settle.

    - An unfinished PDF that nobody wrote to for INCOMPLETE_TIMEOUT goes to failed (the scan was aborted).
    - A finished PDF still lying in single/ after MISSED_AFTER is processed (event missed, or the file
      was already there when scanflow started). Same for a finished pair in multi/.
    - A lone duplex half older than MULTI_TIMEOUT goes to failed (it is not deleted).

    Files older than SWEEP_MAX_AGE are ignored: whatever has been lying in a scan folder for days was
    put or left there by someone, and a restart of scanflow must not start moving it around.
    """
    now = now or time.time()
    age = lambda f: now - os.path.getmtime(f)
    recent = lambda folder: sorted((f for f in glob.glob(os.path.join(folder, "*.pdf")) if age(f) < SWEEP_MAX_AGE),
                                   key=os.path.getmtime)
    with lock:
        for f in recent(w["single_dir"]):
            if pdf_is_complete(f):
                if age(f) >= MISSED_AFTER:
                    process_single(f, w, config, do_rename, watcher_name)
            elif age(f) >= INCOMPLETE_TIMEOUT:
                move_to_failed(f, w["failed_dir"],
                               f"Incomplete PDF {os.path.basename(f)}: no PDF trailer and no write for {int(age(f))}s",
                               watcher_name)
        if not do_multipage:
            return
        for f in recent(w["multi_dir"]):
            if not pdf_is_complete(f) and age(f) >= INCOMPLETE_TIMEOUT:
                move_to_failed(f, w["failed_dir"],
                               f"Incomplete PDF {os.path.basename(f)}: no PDF trailer and no write for {int(age(f))}s",
                               watcher_name)
        pdfs = recent(w["multi_dir"])
        if len(pdfs) == 1 and age(pdfs[0]) >= MULTI_TIMEOUT:
            move_to_failed(pdfs[0], w["failed_dir"],
                           f"No second half after {int(age(pdfs[0]))}s for {os.path.basename(pdfs[0])}", watcher_name)
        elif (len(pdfs) >= 2 and pdf_is_complete(pdfs[0]) and pdf_is_complete(pdfs[1])
              and age(pdfs[1]) >= MISSED_AFTER):
            process_multi(pdfs[0], pdfs[1], w, config, do_rename, watcher_name)


def watch_sweep(w, config, do_rename, do_multipage, lock, watcher_name):
    """Run sweep_once every SWEEP_INTERVAL seconds."""
    while True:
        time.sleep(SWEEP_INTERVAL)
        sweep_once(w, config, do_rename, do_multipage, lock, watcher_name)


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
        old = [f for d in (w["single_dir"], w["multi_dir"]) for f in glob.glob(os.path.join(d, "*.pdf"))
               if time.time() - os.path.getmtime(f) >= SWEEP_MAX_AGE]
        if old:
            log(f"[{name}] {len(old)} PDF(s) older than {SWEEP_MAX_AGE // 3600}h in single/multi are left untouched")

        # One lock per watch set: an event handler and the sweep never work on the same file at once
        lock = threading.Lock()
        t1 = threading.Thread(target=watch_single, args=(w, config, do_rename, lock, f"{name}/single"),
                              name=f"{name}-single", daemon=True)
        t1.start()
        threads.append(t1)

        if do_multipage:
            t2 = threading.Thread(target=watch_multi, args=(w, config, do_rename, lock, f"{name}/multi"),
                                  name=f"{name}-multi", daemon=True)
            t2.start()
            threads.append(t2)

        t3 = threading.Thread(target=watch_sweep, args=(w, config, do_rename, do_multipage, lock, f"{name}/sweep"),
                              name=f"{name}-sweep", daemon=True)
        t3.start()
        threads.append(t3)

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
    log("Notifications: " + ("ntfy" if notify.configure(config) else "off (no [notify] section)"))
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
