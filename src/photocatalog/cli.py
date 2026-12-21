import argparse
import logging
import math
import os
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import bursts, config, dates, db, estimate, exif_extract, keystore, logging_setup, profile, providers, scanner, tags, vision

logger = logging.getLogger(__name__)


def _tag_with_summary(conn, summary, args, folder) -> int:
    """Stage B with the announcement FR-22 asks for: tag a few photos to measure, say what the rest
    will take and cost, and go on only when the user agrees. Returns an exit code (0: carry on).
    A remote service is asked about *before* the first photo leaves, then again with the numbers."""
    provider = providers.default_provider()  # refuses a remote one that was never agreed to
    exclude = [*config.SCAN_EXCLUDE, *(args.exclude or [])]
    scope = {"retry_errors": args.retry_errors, "folder": folder, "exclude": exclude}
    pending = scanner.count_pending(conn, **scope)
    if pending == 0:
        print("  nothing to tag")
        return 0
    sample = config.SAMPLE_PHOTOS
    first = min(sample, pending)
    if provider.remote and not _confirm_remote_start(provider, pending, first, args.yes):
        print(f"  stopped before anything was sent: {pending:,} photos stay pending.", file=sys.stderr)
        return 1
    if pending <= sample:  # the sample is the whole run: too small to need an estimate
        scanner.scan_stage_b(conn, summary, model=args.model, provider=provider, **scope)
        return 0
    print(f"  measuring on {sample} photos before asking you to go on ...")
    attempted: set[int] = set()
    scanner.scan_stage_b(conn, summary, model=args.model, provider=provider, limit=sample,
                         attempted=attempted, **scope)
    latencies = db.recent_tagging_seconds(conn, args.model, summary.tagged)
    if not latencies:
        print("error: none of the first photos could be tagged, so there is no estimate; see the log "
              "and the error column, then run again (--retry-errors)", file=sys.stderr)
        return 1
    remaining = scanner.count_pending(conn, skip_ids=attempted, **scope)
    if remaining == 0:
        return 0
    plan = estimate.build_plan(provider, args.model, remaining, latencies, summary.tokens_in, summary.tokens_out,
                               provider.usage_calls)
    print("Before the rest:")
    for line in plan.lines():
        print(line)
    logger.info("tagging plan: %s", " | ".join(line.strip() for line in plan.lines()))
    if not _confirm(plan, args.yes):
        print(f"  stopped: {remaining:,} photos stay pending and resume on the next scan.", file=sys.stderr)
        return 1
    started = time.monotonic()
    scanner.scan_stage_b(conn, summary, model=args.model, provider=provider, skip_ids=attempted, **scope)
    actual = time.monotonic() - started
    if plan.total_seconds > 0:
        print(f"  estimated about {estimate.format_duration(plan.total_seconds)}, took "
              f"{estimate.format_duration(actual)} ({(actual / plan.total_seconds - 1) * 100:+.0f}%)")
    return 0


def _ask(question: str) -> bool | None:
    """True/False from the user, or None when nobody can answer (no terminal)."""
    if not sys.stdin.isatty():
        return None
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def _confirm_remote_start(provider, pending: int, first: int, assume_yes: bool) -> bool:
    """Before anything is sent to a remote service: which service, how many photos, and a yes."""
    if assume_yes:
        return True
    answer = _ask(f"{first:,} of the {pending:,} photos will be sent now to {provider.describe()} "
                  "to measure speed and cost; nothing more until you have seen them. Continue? [y/N] ")
    if answer is None:
        print("error: this sends photos to a remote service and nobody can confirm it here; "
              "run it in a terminal or add --yes", file=sys.stderr)
        return False
    return answer


def _confirm(plan, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    answer = _ask("Continue? [y/N] ")
    if answer is None:  # a script: the summary is printed and logged; a local model needs no permission
        return not plan.remote
    return answer


def cmd_scan(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser().resolve()
    if not folder.is_dir():
        print(f"error: {folder} is not a directory", file=sys.stderr)
        return 1

    db_path = Path(args.db).expanduser()
    summary = scanner.ScanSummary()
    t0 = time.monotonic()

    with db.open_db(db_path) as conn:
        if not args.no_scan:
            print(f"Scanning {folder} ...")
            scanner.scan_stage_a(
                conn, folder, summary, skip_raw=getattr(args, "skip_raw", False),
                exclude=[*config.SCAN_EXCLUDE, *(args.exclude or [])],
            )
            print(
            f"  {summary.scanned} files seen: "
            f"{summary.added} added, {summary.updated} updated, "
            f"{summary.moved} moved, {summary.unchanged} unchanged, "
            f"{len(summary.skipped)} skipped"
        )
        if summary.skipped:
            for path in summary.skipped:
                print(f"    skipped: {path}")
        if not args.no_scan and config.BURST_AUTO:
            found = bursts.auto_refresh(conn)  # derived, written where it changed: no safety copy; never stops the scan
            if found is None:
                print("  bursts: not refreshed (see the log); `photocatalog bursts detect --apply` can")
            else:
                print(f"  bursts: {len(found.bursts)} ({found.files_in_bursts} files); see them with `photocatalog serve`")

        if not args.no_tag:
            where = f" through {config.PROVIDER_URL}" if config.PROVIDER_KIND == "openai" else ""
            if not args.model:
                args.model = providers.default_model()
                if args.model != config.DEFAULT_VISION_MODEL:
                    print(
                        f"  {config.DEFAULT_VISION_MODEL} is not pulled in Ollama: using {args.model} instead "
                        f"(to use the default: ollama pull {config.DEFAULT_VISION_MODEL})"
                    )
            print(f"Tagging with {args.model}{where} ...")
            try:
                code = _tag_with_summary(conn, summary, args, folder)
            except vision.VisionUnavailable as exc:
                print(f"error: tagging aborted: {exc}", file=sys.stderr)
                print(
                    f"  {summary.tagged} tagged before stopping; "
                    "remaining images stay pending and resume on the next scan.",
                    file=sys.stderr,
                )
                return 1
            if code:
                return code
            avg = summary.tag_wall_seconds / summary.tagged if summary.tagged else 0
            print(
                f"  {summary.tagged} tagged, {summary.tag_errors} errors "
                f"({summary.tag_wall_seconds:.1f}s total, {avg:.1f}s/image average)"
            )

        if args.prune:
            exclude = [*config.SCAN_EXCLUDE, *(args.exclude or [])]
            if scanner.prune(conn, folder=folder, exclude=exclude, dry_run=True):
                backup = _backup_catalog(conn, db_path)  # a file on an unplugged disk looks "missing"
                print(f"Catalog backed up to {backup}")
            removed = scanner.prune(conn, folder=folder, exclude=exclude)
            print(f"Pruned {len(removed)} missing or excluded files under {folder}")

    elapsed = time.monotonic() - t0
    print(f"Done in {elapsed:.1f}s.")
    logger.info("cli scan finished in %.1fs: folder=%s", elapsed, folder)
    return 0


def _port_in_use(host: str, port: int) -> str | None:
    """The address on which something already answers at `port`, if any.

    Binding is not a reliable test: a server on 127.0.0.1 can bind next to another program
    listening on all interfaces (macOS AirPlay on 5000), yet `localhost` may then resolve to
    that other program.
    """
    addresses = [host]
    if host in ("127.0.0.1", "localhost"):
        addresses.append("::1")  # what "localhost" often resolves to
    for address in addresses:
        try:
            with socket.create_connection((address, port), timeout=0.5):
                return address
        except OSError:
            continue
    return None


def _announce_when_listening(url: str, started: float, open_browser: bool = False) -> None:
    for _ in range(300):
        try:
            with socket.create_connection((urlsplit(url).hostname, urlsplit(url).port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    else:
        return
    logger.info("READY after %.1fs: open %s", time.monotonic() - started, url)
    if open_browser:
        _open_in_browser(url)


def _open_in_browser(url: str) -> None:
    """Show the viewer in the default browser; where that cannot be done, say the address (never an error)."""
    import webbrowser

    try:
        opened = webbrowser.open(url)
    except Exception:  # a browser that cannot be started must not stop the viewer
        logger.exception("could not start a browser")
        opened = False
    if not opened:
        print(f"Open {url} in your browser.", file=sys.stderr)


def _local_session():
    """A `requests` session for the viewer on this computer: it ignores HTTP_PROXY and the like, which
    would send a call to 127.0.0.1 to a proxy that cannot reach it."""
    import requests

    session = requests.Session()
    session.trust_env = False
    return session


def _viewer_url(host: str, port: int) -> str:
    """The address of the viewer; an IPv6 host needs its brackets (`http://[::1]:8765/`)."""
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}/"


def _is_our_viewer(host: str, port: int) -> bool:
    """True when what answers on this port is a Photocatalog viewer (it says so at /ping)."""
    import requests

    try:
        with _local_session() as session:
            body = session.get(_viewer_url(host, port) + "ping", timeout=2).json()
    except (requests.RequestException, ValueError):
        return False
    return isinstance(body, dict) and body.get("app") == "photocatalog"


def _asks_for_other_settings(args: argparse.Namespace) -> bool:
    """True when the command line asks for something a viewer that already runs cannot take on now."""
    other_db = Path(args.db).expanduser() != Path(config.DEFAULT_DB_PATH).expanduser()
    return bool(other_db or args.allow_host or args.debug)


def _is_loopback(host: str) -> bool:
    """True for 127.0.0.0/8, ::1 and the name `localhost`; False for anything reachable from the network."""
    import ipaddress

    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"  # any other name could resolve to a LAN address


def cmd_stop(args: argparse.Namespace) -> int:
    """Ask the viewer running on this computer to stop (what the "Stop viewer" button does)."""
    import requests

    if not _is_loopback(args.host):
        print(f"error: {args.host!r} is not this computer; the viewer only runs on 127.0.0.1, ::1 or localhost.", file=sys.stderr)
        return 2
    url = _viewer_url(args.host, args.port) + "quit"
    try:
        with _local_session() as session:
            resp = session.post(url, headers={"Accept": "application/json"}, timeout=5)
        body = resp.json() if resp.ok else {}
    except requests.ConnectionError:
        print(f"No viewer is running on port {args.port}.", file=sys.stderr)
        return 1
    except (requests.RequestException, ValueError):
        body = {}
    if body.get("app") != "photocatalog":
        print(
            f"error: whatever answers on port {args.port} did not confirm it is the photocatalog viewer "
            f"(an older version has no stop command: end it with its process, or from the terminal it "
            f"runs in with Ctrl+C).",
            file=sys.stderr,
        )
        return 1
    print(f"Viewer on port {args.port} stopped." + (" A running scan was stopped too." if body.get("scan_stopped") else ""))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .viewer.app import create_app, normalize_host

    if not _is_loopback(args.host):
        # The viewer has no login and exposes every photo path and an endpoint that opens files.
        print(
            f"error: refusing to listen on {args.host!r}: the viewer has no authentication, so it "
            f"only runs on this computer (127.0.0.1, ::1 or localhost).",
            file=sys.stderr,
        )
        return 2

    started = time.monotonic()
    db_path = Path(args.db).expanduser()
    url = _viewer_url(args.host, args.port)

    busy = _port_in_use(args.host, args.port)
    if busy is not None and args.open and _is_our_viewer(busy, args.port):
        if _asks_for_other_settings(args):
            # opening the running viewer would show another catalog or configuration than the one asked for
            print(
                f"error: a viewer is already running on port {args.port} with its own settings, so --db, "
                f"--allow-host and --debug cannot apply to it. Stop it with `photocatalog stop` first, or "
                f"pick another port with --port.",
                file=sys.stderr,
            )
            return 1
        print(f"The viewer is already running: {url}")
        _open_in_browser(url)
        return 0
    if busy is not None:
        print(
            f"error: port {args.port} is already in use (answers on {busy}). Is another "
            f"`photocatalog serve` still running? On macOS, port 5000 belongs to the AirPlay "
            f"Receiver. Pick another with --port.",
            file=sys.stderr,
        )
        return 1

    logger.info("opening catalog %s", db_path)
    with db.open_db(db_path) as conn:  # applies pending migrations/indexes now, not on the first page load
        images = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        tag_count = conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0]
    logger.info(
        "catalog ready in %.1fs: %d images, %d tags (%.0f MB)",
        time.monotonic() - started, images, tag_count, db_path.stat().st_size / 1e6,
    )

    allowed = []
    for given in args.allow_host or ():
        name = normalize_host(given)
        if not name:
            print(f"error: --allow-host {given!r} has no host name in it (give the name the proxy is reached as, "
                  "e.g. mac.tail1234.ts.net)", file=sys.stderr)
            return 2
        allowed.append(name)
    allowed = tuple(dict.fromkeys(allowed))
    app = create_app(db_path, allowed_hosts=allowed)
    if allowed:
        print(f"  reachable through a proxy on this computer as {', '.join(allowed)}: every request counts as "
              "coming from another machine, so opening files, the folder dialog, the Trash and Stop viewer are refused",
              file=sys.stderr)
    logger.info("starting web server on %s (Ctrl+C to stop)", url)
    if args.debug:
        # The reloader runs this twice: the parent only watches the files, the child serves (and is
        # restarted on every edit). The parent opens the page, once; the child must not.
        if args.open and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
            threading.Thread(target=_announce_when_listening, args=(url, started, True), daemon=True).start()
        app.run(host=args.host, port=args.port, debug=args.debug)
        return 0

    # Our own server loop rather than app.run: "Stop viewer" has to end it from another thread,
    # and `shutdown` does that whether or not the process can receive Ctrl+C.
    from werkzeug.serving import make_server

    server = make_server(args.host, args.port, app, threaded=True)
    # only now: with the port ours, so a second launch that lost the race dies without opening a page
    threading.Thread(target=_announce_when_listening, args=(url, started, args.open), daemon=True).start()
    app.config["STOP_SERVER"] = server.shutdown
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    logger.info("viewer stopped")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    with db.open_db(db_path) as conn:
        data = db.stats(conn)

    print(f"Total images: {data['total_images']}")
    print("By status:")
    for status, count in data["by_status"].items():
        print(f"  {status}: {count}")
    print("Top tags:")
    for name, count in data["top_tags"]:
        print(f"  {name}: {count}")
    if data["model_stats"]:
        print("Tagging speed by model:")
        for row in data["model_stats"]:
            avg = row["avg_seconds"]
            avg_str = f"{avg:.1f}s/image" if avg is not None else "n/a"
            print(f"  {row['model']}: {row['successes']}/{row['n']} ok, {avg_str} average")
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    with db.open_db(db_path) as conn:
        missing = [
            row["path"]
            for row in conn.execute("SELECT path FROM images")
            if not Path(row["path"]).exists()
        ]
        if not missing:
            print("Nothing to prune.")
            return 0

        print(f"{len(missing)} missing file(s):")
        for path in missing:
            print(f"  {path}")

        if not args.yes:
            answer = input("Remove these from the catalog? [y/N] ")
            if answer.strip().lower() != "y":
                print("Aborted.")
                return 0

        backup = _backup_catalog(conn, db_path)  # a file that is only on an unplugged disk looks "missing"
        removed = scanner.prune(conn)
        print(f"Removed {len(removed)} entries. Backup: {backup}")
    return 0


def cmd_removed(args: argparse.Namespace) -> int:
    """The photos taken out of the catalog on purpose (files kept): list them, or let scans see them again."""
    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"error: {db_path} does not exist", file=sys.stderr)
        return 1
    with db.open_db(db_path) as conn:
        if args.release_all or args.release:
            n = db.forget_removed(conn, None if args.release_all else str(Path(args.release).expanduser().resolve()))
            print(f"{n} path(s) released: the next scan adds them back." if n else "No such path in the list.")
            return 0
        rows = db.removed_paths(conn)
    if not rows:
        print("No photo was taken out of the catalog with its file kept.")
        return 0
    print(f"{len(rows)} photo(s) taken out of the catalog; scans skip them:")
    for row in rows:
        print(f"  {row['path']}  ({row['removed_at'][:10]})")
    print("To bring one back: photocatalog removed --release PATH (or --release-all), then scan again.")
    return 0


def cmd_compact(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"error: {db_path} does not exist", file=sys.stderr)
        return 1
    before = db_path.stat().st_size
    with db.open_db(db_path) as conn:
        backup = _backup_catalog(conn, db_path)  # slimming drops stored EXIF for good
        print(f"Backup: {backup}")
        slimmed = db.slim_stored_exif(conn, exif_extract.slim_exif)
        print(f"Slimmed EXIF of {slimmed} images, reclaiming disk space ...")
        conn.execute("VACUUM")
    after = db_path.stat().st_size
    print(f"{db_path}: {before / 1e6:.0f} MB -> {after / 1e6:.0f} MB")
    return 0


_REASON_LABELS = {
    "plural": "plural -> existing singular",
    "synonym": "synonyms",
    "formatting": "formatting (underscores, case, spaces)",
    "word order": "same words, different order",
}


def _backup_catalog(conn, db_path: Path) -> Path:
    return db.backup_catalog(conn, db_path)


def cmd_tags(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"error: {db_path} does not exist", file=sys.stderr)
        return 1

    with db.open_db(db_path) as conn:
        if args.tags_command == "merge":
            canonical = tags.normalize_name(args.into)
            aliases = {tags.normalize_name(a): canonical for a in args.aliases}
            if not canonical or "" in aliases or canonical in aliases:
                print("error: invalid tag name (empty, junk, or merged into itself)", file=sys.stderr)
                return 1
            backup = _backup_catalog(conn, db_path)
            tags.apply_aliases(conn, aliases)
            print(f"Merged {', '.join(sorted(aliases))} into '{canonical}' (backup: {backup})")
            return 0

        plan = tags.plan_consolidation(conn)
        reasons: dict[str, int] = {}
        for reason in plan.reasons.values():
            reasons[reason] = reasons.get(reason, 0) + 1
        print(f"Tags: {plan.distinct_before} -> {plan.distinct_after} distinct")
        for reason, label in _REASON_LABELS.items():
            print(f"  {label}: {reasons.get(reason, 0)}")
        print(f"  junk to delete: {len(plan.delete)}  {plan.delete[:8]}")
        print("Largest merges:")
        biggest = sorted(plan.aliases, key=lambda a: -plan.usage[a])[:20]
        for alias in biggest:
            print(f"  {alias} ({plan.usage[alias]}) -> {plan.aliases[alias]}  [{plan.reasons[alias]}]")

        if not args.apply:
            print("Dry run. Re-run with --apply to merge (the catalog is backed up first).")
            return 0
        backup = _backup_catalog(conn, db_path)
        tags.apply_aliases(conn, plan.aliases, delete=plan.delete)
        print(f"Applied. Backup: {backup}")
    return 0


def _burst_line(burst) -> str:
    first, last = burst[0].when, burst[-1].when
    end = last.strftime("%H:%M:%S") if first.date() == last.date() else last.strftime("%Y-%m-%d %H:%M:%S")
    folder = burst[0].paths[0].replace("\\", "/").rsplit("/", 1)[0]
    return f"  {len(burst):3d} shots  {burst[0].camera}  {first:%Y-%m-%d %H:%M:%S} -> {end}  {folder}"


def cmd_bursts(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"error: {db_path} does not exist", file=sys.stderr)
        return 1

    with db.open_db(db_path) as conn:
        if args.bursts_command == "clear":
            backup = _backup_catalog(conn, db_path)
            n = bursts.clear(conn)
            print(f"Cleared the burst number of {n} photos (nothing else touched; backup: {backup})")
            return 0

        gap = args.gap if args.gap is not None else config.BURST_GAP_SECONDS
        if not (math.isfinite(gap) and gap > 0):
            print("error: --gap must be a number of seconds more than 0", file=sys.stderr)
            return 1
        plan = bursts.plan_detection(conn, gap)
        print(f"Photos with a camera model and a time: {plan.considered}  ({plan.skipped} left out: no camera or no usable time)")
        print(f"Shots (a RAW+JPEG pair counts once): {plan.shots}")
        print(f"Bursts (shots of one camera at most {gap:g} s apart): {len(plan.bursts)}, with {plan.files_in_bursts} photos")
        print("  by size: " + "   ".join(f"{k} shots: {v}" for k, v in plan.size_classes().items()))
        if plan.bursts:
            print("Largest:")
            for burst in sorted(plan.bursts, key=len, reverse=True)[:5]:
                print(_burst_line(burst))
        if not args.apply:
            print("Dry run. Re-run with --apply to store them (the catalog is backed up first); a scan keeps them up to date.")
            return 0
        backup = _backup_catalog(conn, db_path)
        changed = bursts.apply_plan(conn, plan)
        print(f"Stored: {changed} photos changed. Backup: {backup}")
    return 0


def cmd_dates(args: argparse.Namespace) -> int:
    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        print(f"error: {db_path} does not exist", file=sys.stderr)
        return 1

    with db.open_db(db_path) as conn:
        if args.dates_command == "clear":
            backup = _backup_catalog(conn, db_path)
            n = dates.clear_inferred(conn, args.source)
            print(f"Cleared {n} guessed dates (EXIF dates untouched; backup: {backup})")
            return 0

        originals = [Path(p).expanduser() for p in args.originals]
        missing = [str(p) for p in originals if not p.is_dir()]
        if missing:
            print(f"error: not a folder: {', '.join(missing)}", file=sys.stderr)
            return 1
        sources = tuple(args.sources)
        if "original" in sources and not originals:
            sources = tuple(s for s in sources if s != "original")

        cameras = dict(config.DATE_CAMERAS)  # the profile's; --camera on the command line wins
        for spec in args.camera:
            folder, sep, model = spec.partition("=")
            if not sep or not folder.strip("/ ") or not model.strip():
                print(f"error: --camera expects FOLDER=MODEL, got {spec!r}", file=sys.stderr)
                return 1
            cameras[folder] = model

        plan = dates.plan_inference(
            conn,
            sources=sources,
            originals=originals,
            progress=print,
            include_unchecked=args.include_unchecked,
            cameras=cameras,
            max_gap=args.max_gap,
        )
        by_source = plan.by_source()
        print(f"Photos with no usable date and no guess yet: {plan.undated}")
        for source in dates.ALL_SOURCES:
            if source not in sources:
                continue
            line = f"  {source}: {by_source.get(source, 0)}"
            if source in ("original", "sequence") and plan.originals_read:
                line += f"   ({plan.originals_read} originals read)"
            print(line)
            if source == "twin" and plan.twin_check and plan.twin_check[0]:
                checked, right, confirmed, confirmed_right = plan.twin_check
                print(
                    f"      rule tried on photos with a known date: right {100 * right // checked}% of {checked}; "
                    f"{100 * confirmed_right // max(confirmed, 1)}% of {confirmed} when the neighbouring shots agree"
                )
            if source in ("twin", "original"):
                skipped = []
                if plan.contradicted.get(source):
                    skipped.append(f"{plan.contradicted[source]} dropped: neighbouring shots disagree")
                if plan.unchecked.get(source):
                    skipped.append(f"{plan.unchecked[source]} left out: no neighbouring shots to confirm")
                if plan.ambiguous.get(source):
                    skipped.append(f"{plan.ambiguous[source]} skipped: the name matches several days")
                for note in skipped:
                    print(f"      {note}")
        if plan.conflicts:
            print(f"  {plan.conflicts} photos where two sources disagree (the more trusted one is used)")
        print(f"Guessed: {len(plan.guesses)}  still without a date: {plan.undated - len(plan.guesses)}")
        for guess in plan.guesses[:6]:
            print(f"  {guess.day}  [{guess.source}]  {guess.path}")

        if not args.apply:
            print("Dry run. Re-run with --apply to store them (the catalog is backed up first).")
            return 0
        backup = _backup_catalog(conn, db_path)
        written = dates.apply_plan(conn, plan)
        print(f"Stored {written} guessed dates. Backup: {backup}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="photocatalog")
    subparsers = parser.add_subparsers(dest="command")  # no command = `serve --open` (see main)

    scan_p = subparsers.add_parser("scan", help="Scan a folder and update the catalog")
    scan_p.add_argument("folder")
    scan_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    scan_p.add_argument(
        "--model", default=None,
        help="Vision model (default: the profile's, else the fastest known one that Ollama has pulled)",
    )
    scan_p.add_argument(
         "--no-tag", action="store_true", help="Skip the Ollama vision tagging stage"
      )
    scan_p.add_argument(
         "--no-scan",
         action="store_true",
         help="Skip the folder walk (Stage A); only run tagging on pending images",
      )
    scan_p.add_argument(
        "--yes", action="store_true",
        help="go on to tag the rest without asking after the time and cost are shown (needed in scripts for a remote provider)",
    )
    scan_p.add_argument(
        "--retry-errors", action="store_true", help="Also retry previously failed images"
    )
    scan_p.add_argument(
        "--exclude", action="append", metavar="PATTERN",
        help="leave out folders or files matching PATTERN (repeatable; added to [scan] exclude in the settings file)",
    )
    scan_p.add_argument(
        "--prune",
        action="store_true",
        help="Remove catalog entries under the scanned folder whose files are gone",
    )
    scan_p.set_defaults(func=cmd_scan)

    serve_p = subparsers.add_parser("serve", help="Run the local catalog viewer")
    serve_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    serve_p.add_argument("--debug", action="store_true")
    serve_p.add_argument("--open", action="store_true",
                         help="open the viewer in the browser once it is up (if it already runs, just open it)")
    serve_p.add_argument("--allow-host", action="append", metavar="NAME",
                         help="a name a proxy on this computer (e.g. `tailscale serve`) reaches the viewer as; "
                              "all requests are then treated as remote, so nothing that acts on this computer works")
    serve_p.set_defaults(func=cmd_serve)

    stop_p = subparsers.add_parser("stop", help="Stop the viewer that `serve` started")
    stop_p.add_argument("--host", default="127.0.0.1")
    stop_p.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    stop_p.set_defaults(func=cmd_stop)

    stats_p = subparsers.add_parser("stats", help="Show catalog statistics")
    stats_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    stats_p.set_defaults(func=cmd_stats)

    prune_p = subparsers.add_parser("prune", help="Remove entries for missing files")
    prune_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    prune_p.add_argument("--yes", action="store_true", help="Skip confirmation")
    prune_p.set_defaults(func=cmd_prune)

    removed_p = subparsers.add_parser(
        "removed", help="List the photos you took out of the catalog (files kept), or let scans see them again"
    )
    removed_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    removed_p.add_argument("--release", metavar="PATH", help="let scans see this file again")
    removed_p.add_argument("--release-all", action="store_true", help="let scans see all of them again")
    removed_p.set_defaults(func=cmd_removed)

    compact_p = subparsers.add_parser(
        "compact",
        help="Strip unused EXIF blobs (MakerNote) from existing entries and shrink the DB file",
    )
    compact_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    compact_p.set_defaults(func=cmd_compact)

    tags_p = subparsers.add_parser("tags", help="Consolidate the tag vocabulary")
    tags_sub = tags_p.add_subparsers(dest="tags_command", required=True)
    consolidate_p = tags_sub.add_parser(
        "consolidate", help="Merge plurals, synonyms and spelling variants (dry run unless --apply)"
    )
    consolidate_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    consolidate_p.add_argument("--apply", action="store_true")
    merge_p = tags_sub.add_parser("merge", help="Merge specific tags into one")
    merge_p.add_argument("aliases", nargs="+", help="tags to fold into --into")
    merge_p.add_argument("--into", required=True)
    merge_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    tags_p.set_defaults(func=cmd_tags)

    dates_p = subparsers.add_parser("dates", help="Guess dates for photos whose file has none")
    dates_sub = dates_p.add_subparsers(dest="dates_command", required=True)
    infer_p = dates_sub.add_parser(
        "infer",
        help="Guess from the file name, same-named photos of the same camera, and originals in other folders "
        "(dry run unless --apply)",
    )
    infer_p.add_argument(
        "--originals",
        nargs="+",
        default=[],
        metavar="FOLDER",
        help="folders (not in the catalog) holding originals, e.g. the RAWs a stripped export came from",
    )
    infer_p.add_argument(
        "--camera",
        action="append",
        default=[],
        metavar="FOLDER=MODEL",
        help='the camera model of a folder that has no dated photo to learn it from, e.g. --camera "Canon M50=EOS M50" '
        "(repeatable; FOLDER is a folder name or path)",
    )
    infer_p.add_argument(
        "--max-gap",
        type=int,
        default=0,
        metavar="DAYS",
        help="sequence source: accept a photo whose neighbouring dated shots are up to DAYS apart and use the nearer "
        "one's day (default 0: both must share the day, which is exact)",
    )
    infer_p.add_argument("--sources", nargs="+", choices=list(dates.ALL_SOURCES), default=list(config.DATE_SOURCES or dates.ALL_SOURCES))
    infer_p.add_argument(
        "--include-unchecked",
        action="store_true",
        help="also keep twin/original guesses that have no neighbouring shots to confirm them (less certain)",
    )
    infer_p.add_argument("--apply", action="store_true")
    infer_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    clear_p = dates_sub.add_parser("clear", help="Forget guessed dates (EXIF dates are never touched)")
    clear_p.add_argument("--source", choices=list(dates.ALL_SOURCES), help="only the guesses from this source")
    clear_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    dates_p.set_defaults(func=cmd_dates)

    bursts_p = subparsers.add_parser("bursts", help="Find bursts (several shots of one camera seconds apart)")
    bursts_sub = bursts_p.add_subparsers(dest="bursts_command", required=True)
    detect_p = bursts_sub.add_parser(
        "detect", help="Group the shots from the camera and the EXIF time, no image read (dry run unless --apply)"
    )
    detect_p.add_argument("--gap", type=float, default=None, help="seconds between shots of one burst (default 3, or the profile's)")
    detect_p.add_argument("--apply", action="store_true")
    detect_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    bclear_p = bursts_sub.add_parser("clear", help="Forget the bursts (nothing else is touched)")
    bclear_p.add_argument("--db", default=str(config.DEFAULT_DB_PATH))
    bursts_p.set_defaults(func=cmd_bursts)

    paths_p = subparsers.add_parser("paths", help="Show where the settings file, catalog, thumbnails and logs are")
    paths_p.set_defaults(func=cmd_paths)

    provider_p = subparsers.add_parser("provider", help="Where photos are tagged: the remote provider, its key and your consent")
    provider_sub = provider_p.add_subparsers(dest="provider_command", required=True)
    provider_sub.add_parser("status", help="Show the provider in use and whether it is ready")
    setup_p = provider_sub.add_parser("setup", help="Agree to send photos to the provider in the settings file and store its key")
    setup_p.add_argument("--yes", action="store_true", help="agree without being asked (scripts)")
    setup_p.add_argument("--no-key", action="store_true", help="the server needs no key (e.g. one on your own network)")
    provider_sub.add_parser("guide", help="A short guide to tagging through a remote service")
    forget_p = provider_sub.add_parser("forget", help="Remove the stored key and the consent for a provider")
    forget_p.add_argument("--url", help="the address to forget (default: the one in the settings file)")
    provider_p.set_defaults(func=cmd_provider)

    return parser


def _forget_provider(args: argparse.Namespace) -> int:
    urls = [args.url.rstrip("/")] if args.url else [config.PROVIDER_URL] if config.PROVIDER_URL else []
    if not urls:
        known = providers.recorded_endpoints()
        if not known:
            print("nothing to forget: no remote provider was ever set up")
            return 0
        print("name the address to forget with --url; set up so far:\n  " + "\n  ".join(known), file=sys.stderr)
        return 1
    status = 0
    for url in urls:
        providers.forget_consent(url)  # first: without consent nothing is sent anyway
        try:
            keystore.delete(url)
        except keystore.KeyStoreUnavailable as exc:
            print(f"error: the consent for {url} is removed, but its key may still be in the keyring: {exc}", file=sys.stderr)
            status = 1
            continue
        print(f"removed the stored key and the consent for {url}")
    return status


def cmd_provider(args: argparse.Namespace) -> int:
    kind, url = config.PROVIDER_KIND, config.PROVIDER_URL
    if args.provider_command == "guide":
        print(providers.guide())
        return 0
    if args.provider_command == "forget":
        return _forget_provider(args)
    if kind != "openai":
        print(f"provider: Ollama at {config.OLLAMA_URL} (photos stay on your machine or network)")
        if args.provider_command != "status":
            print("nothing to do: add a [provider] table with kind = \"openai\" and a base_url to the settings file first "
                  f"({config.profile_path()}); `photocatalog provider guide` explains how", file=sys.stderr)
            return 1
        return 0
    if args.provider_command == "status":
        agreed = providers.has_consent(kind, url)
        print(f"provider: OpenAI-compatible server at {url}")
        print(f"agreed to send photos there: {'yes' if agreed else 'no (run: photocatalog provider setup)'}")
        print(f"API key from: {keystore.where(url)}")
        return 0
    # setup
    print(providers.disclosure(url))
    print("  (`photocatalog provider guide` explains the steps)")
    try:
        if not args.yes and input("Type 'yes' to agree and send photos there: ").strip().lower() != "yes":
            print("not agreed; nothing was stored", file=sys.stderr)
            return 1
        ask_for_key = not args.no_key and not args.yes and sys.stdin.isatty()
        if ask_for_key:
            import getpass

            key = getpass.getpass("API key (it is stored in the system keyring; Enter for none): ").strip()
            if key:
                keystore.set_key(url, key)
    except (EOFError, KeyboardInterrupt):
        print("\nstopped; nothing was agreed", file=sys.stderr)
        return 1
    except keystore.KeyStoreUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    providers.record_consent(kind, url)
    print(f"ready: photos will be sent to {url}")
    print(f"API key from: {keystore.where(url)}" + ("" if keystore.get(url) else "  (a server that needs one will refuse: run again without --yes, or set the variable)"))
    return 0


def cmd_paths(args: argparse.Namespace) -> int:
    print(f"settings file: {config.profile_path()}  ({'found' if config.profile_path().is_file() else 'not created'})")
    print(f"data folder:   {config.DATA_DIR}")
    print(f"catalog:       {config.DEFAULT_DB_PATH}")
    print(f"thumbnails:    {config.THUMBNAILS_DIR}")
    print(f"logs:          {config.LOG_DIR}")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        profile.load_and_apply()  # before the parser: its --db and --model defaults come from it
    except profile.ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        logging_setup.setup_logging()
    except OSError as exc:
        print(f"error: cannot write to the data folder {config.DATA_DIR}: {exc}", file=sys.stderr)
        return 2
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:  # NFR-4a: the bare command starts the app and shows it
        args = parser.parse_args(["serve", "--open"])
    try:
        return args.func(args)
    except db.CatalogTooNew as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
