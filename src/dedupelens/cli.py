"""Command-line interface. It prints results; the service does the real work."""

import argparse
import os
import socket
import sys
import tempfile
import threading
import webbrowser
from collections.abc import Sequence
from getpass import getpass
from pathlib import Path

from .metrics import deduplication_ratio
from .resolver import CleanupError
from .scanner import ScanResult
from .samples import create_sample_data
from .service import CleanupPlan, Service, default_data_dir, model_dir
from .similarity import SimilarPair


MAX_PAIRS_SHOWN = 50


def format_size(size_bytes: int) -> str:
    """Turn a byte count into readable text, such as 2048 -> '2.0 KB'."""
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def print_report(scan_id: int, result: ScanResult) -> None:
    print(f"Scanned: {result.root}\n")

    for number, group in enumerate(result.duplicate_groups, start=1):
        print(
            f"Group {number}: {len(group.files)} identical files, "
            f"{format_size(group.size_bytes)} each (SHA-256 {group.sha256[:12]}...)"
        )
        for file in group.files:
            print(f"  {file.path.relative_to(result.root)}")
        print()

    print(f"Files scanned:     {len(result.files)}")
    print(f"Total size:        {format_size(result.total_bytes)}")
    print(f"Duplicate files:   {result.duplicate_count}")
    print(f"Reclaimable space: {format_size(result.reclaimable_bytes)}")
    ratio = deduplication_ratio(result.total_bytes, result.reclaimable_bytes)
    print(f"Dedup ratio:       {ratio:.2f}")
    print(f"Empty files:       {len(result.empty_files)}")
    if result.hard_links:
        print(f"Extra hard links:  {len(result.hard_links)} (use no extra space)")
    print(f"\nSaved as scan {scan_id}. None of the scanned files were changed.")
    if result.duplicate_groups:
        print(f"Preview a cleanup with: dedupelens clean {scan_id}")


def print_plan(plan: CleanupPlan) -> None:
    previous_kept = None
    for item in plan.items:
        if item.kept != previous_kept:
            print(f"KEEP  {item.kept_path}")
            previous_kept = item.kept
        print(f"  move  {item.path} ({format_size(item.file.size_bytes)})")
    print(f"\n{len(plan.items)} file(s) to move, {format_size(plan.total_bytes)} in total.")


# Each command below returns an exit code: 0 for success, 1 for a problem.


def run_scan(service: Service, folder: str) -> int:
    scan_id, result = service.scan(folder)
    print_report(scan_id, result)
    if result.errors:
        print(f"\nCould not read {len(result.errors)} item(s):", file=sys.stderr)
        for error in result.errors:
            print(f"  {error.path}: {error.message}", file=sys.stderr)
        return 1
    return 0


def run_history(service: Service) -> int:
    scans = service.history()
    if not scans:
        print("No scans yet.")
    for scan in scans:
        print(f"Scan {scan.id}  {scan.started_at}  {scan.status}")
        print(f"  {scan.root_path}")
        ratio = deduplication_ratio(scan.total_bytes, scan.reclaimable_bytes)
        print(
            f"  {scan.files_scanned} files, {scan.duplicate_count} duplicates, "
            f"{format_size(scan.reclaimable_bytes)} reclaimable, ratio {ratio:.2f}"
        )
        if scan.similar_count:
            print(f"  {scan.similar_count} near-duplicate pair(s)")
    return 0


def print_photos(pairs: list[SimilarPair], limit: int | None) -> None:
    from .similarity.photos import describe_photo

    if not pairs:
        return
    print(f"\nSimilar photos: {len(pairs)} pair(s)")
    print("These look alike, but may be two different shots. Compare them yourself.")
    for pair in pairs[:limit]:
        print()
        for path in (pair.left, pair.right):
            print(f"  {path}\n    {describe_photo(Path(path))}")
    if limit is not None and len(pairs) > limit:
        print(f"\nShowing the first {limit}. Add --all to see every pair.")


def print_related(pairs: list[SimilarPair], limit: int | None) -> None:
    # No percentages: the model scores texts that disagree as highly as real rewrites.
    print(f"\nPossibly related documents: {len(pairs)} pair(s)")
    print("These cover a similar topic, but the facts may disagree. Read both.")
    for pair in pairs[:limit]:
        print(f"\n  {pair.left}\n  {pair.right}")
    if limit is not None and len(pairs) > limit:
        print(f"\nShowing the first {limit}. Add --all to see every pair.")


def run_download_model() -> int:
    from .similarity.meaning import MODEL_FILES, MODEL_NAME, download_model

    size = format_size(sum(file.size_bytes for file in MODEL_FILES))
    print(f"Getting {MODEL_NAME} ({size}) from huggingface.co ...")
    download_model(model_dir())
    print(f"Ready in {model_dir()}")
    print("Use it with: python -m dedupelens similar SCAN_ID --meaning")
    return 0


def run_similar(
    service: Service,
    scan_id: int,
    show_all: bool,
    meaning: bool,
    ask_password: bool,
    read_scans: bool,
    thresholds: dict[str, float],
) -> int:
    from .similarity.extract import LOCKED, NO_TEXT

    passwords = ask_for_passwords() if ask_password else []
    result = service.find_similar(scan_id, meaning, passwords, read_scans, **thresholds)
    pairs = [pair for pair in result.pairs if pair.kind in ("document", "row")]
    limit = None if show_all else MAX_PAIRS_SHOWN
    shown = pairs[:limit]
    for pair in shown:
        print(f"{pair.score:.0%} similar {pair.kind}s")
        for location, text in (
            (pair.left, pair.left_text),
            (pair.right, pair.right_text),
        ):
            print(f"  {location}")
            if text:
                print(f"    {text}")
        print()
    print(f"{len(pairs)} near-duplicate pair(s) to review. No files were changed.")
    if len(shown) < len(pairs):
        print(f"Showing the first {len(shown)}. Add --all to see every pair.")
    print_photos([p for p in result.pairs if p.kind == "photo"], limit)
    if meaning:
        print_related([p for p in result.pairs if p.kind == "related"], limit)

    if result.skipped:
        print(f"\nCould not compare {len(result.skipped)} file(s):", file=sys.stderr)
        for error in result.skipped:
            print(f"  {error.path}: {error.message}", file=sys.stderr)
        messages = {error.message for error in result.skipped}
        if LOCKED in messages:
            print("Add --password to open locked files.", file=sys.stderr)
        if NO_TEXT in messages and not read_scans:
            print("Add --scans to read scanned PDFs. This is slower.", file=sys.stderr)
        return 1
    return 0


def ask_for_passwords() -> list[str]:
    """Ask, instead of taking them as arguments, which the terminal would remember."""
    print("Type a password and press Enter. Nothing appears as you type.")
    print("Press Enter on its own when you are done. Passwords are not saved.")
    passwords = []
    while password := getpass("Password: "):
        passwords.append(password)
    return passwords


def run_clean(service: Service, scan_id: int, quarantine: bool) -> int:
    plan = service.preview(scan_id)
    if not plan.items:
        print("Nothing to clean up.")
        return 0

    print_plan(plan)
    if not quarantine:
        print("This is only a preview. Add --quarantine to move these files.")
        return 0

    try:
        reply = input('Type "yes" to move these files to quarantine: ')
    except EOFError:  # There is no keyboard, for example in a script.
        reply = ""
    if reply.strip().lower() != "yes":
        print("Cancelled. Nothing was moved.")
        return 0

    outcomes = service.clean_up(plan)
    problems = [outcome for outcome in outcomes if outcome.status != "quarantined"]
    print(f"Moved {len(outcomes) - len(problems)} file(s) to quarantine.")
    for outcome in problems:
        print(f"  {outcome.status}: {outcome.path}: {outcome.message}", file=sys.stderr)
    return 1 if problems else 0


def run_quarantine(service: Service) -> int:
    actions = service.quarantined()
    if not actions:
        print("Quarantine is empty.")
        return 0
    for action in actions:
        print(f"{action.id:>4}  {format_size(action.size_bytes):>9}  {action.original_path}")
    total = sum(action.size_bytes for action in actions)
    print(f"\n{len(actions)} file(s) using {format_size(total)}.")
    print("Restore with: dedupelens restore ID")
    return 0


def run_restore(service: Service, action_ids: list[int]) -> int:
    exit_code = 0
    for action_id in action_ids:
        try:
            print(f"Restored {service.restore(action_id)}")
        except CleanupError as error:
            print(f"Error: {error}", file=sys.stderr)
            exit_code = 1
    return exit_code


def similarity_score(text: str) -> float:
    """Check a threshold typed by the user."""
    try:
        value = float(text)
    except ValueError:
        value = -1
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return value


def run_demo(host: str, port: int, open_browser: bool) -> int:
    """Open the dashboard on made-up files that are deleted afterwards."""
    with tempfile.TemporaryDirectory(
        prefix="dedupelens-demo-", ignore_cleanup_errors=True
    ) as folder:
        sample = Path(folder) / "sample"
        create_sample_data(sample)
        print("Demo mode: only generated files are used, and they are deleted at the end.")
        return run_web(
            host, port, [str(sample / "files")], open_browser, Path(folder) / "data"
        )


def run_web(
    host: str, port: int, folders: list[str], open_browser: bool, data_dir: Path
) -> int:
    # Loaded here so that the other commands start quickly.
    import uvicorn

    from .api.app import create_app

    allowed = [Path(folder).resolve() for folder in folders] or [Path.home()]
    for folder in allowed:
        if not folder.is_dir():
            raise NotADirectoryError(f"Not a folder: {folder}")

    if host != "127.0.0.1":
        print(
            "Warning: other computers may be able to connect. There is no login.",
            file=sys.stderr,
        )
    try:
        # Otherwise the browser would open whichever app is already there.
        socket.create_server((host, port)).close()
    except OSError:
        print(
            f"Error: port {port} is not available. Try --port {port + 1}", file=sys.stderr
        )
        return 1

    address = f"http://127.0.0.1:{port}"
    print(f"DedupeLens is starting at {address}. Press Ctrl+C to stop it.")
    print("It can open these folders, and anything inside them:")
    for folder in allowed:
        print(f"  {folder}")
    if open_browser:
        threading.Timer(1.5, webbrowser.open, [address]).start()
    app = create_app(data_dir, allowed)
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


def run_website(args: argparse.Namespace) -> int:
    from .api.sign_in import SignInError

    data_dir = default_data_dir()
    try:
        if args.command == "set-up-sign-in":
            return run_set_up_sign_in(data_dir)
        return run_online(args, data_dir)
    except (SignInError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


def run_online(args: argparse.Namespace, data_dir: Path) -> int:
    import uvicorn

    from .api.limits import Sizes
    from .api.online import create_online_app
    from .api.sign_in import SignIn, SignInError, load_settings

    # Hosts such as Google Cloud Run pass settings through the environment.
    port = args.port or int(os.environ.get("PORT") or 8400)
    given = args.domain or os.environ.get("DEDUPELENS_DOMAIN", "").split(",")
    # An address copied from the browser also has "https://" and "/" around the name.
    domains = [d.strip().removeprefix("https://").strip("/") for d in given if d.strip()]
    sizes = Sizes.for_memory(args.memory) if args.memory else Sizes()

    is_public = bool(domains)
    names = domains or ["127.0.0.1", "localhost"]
    address = f"https://{names[0]}" if is_public else f"http://127.0.0.1:{port}"
    settings = load_settings(data_dir)
    if settings is None and is_public:
        raise SignInError("A public site needs sign-in. Run: dedupelens set-up-sign-in")
    sign_in = SignIn(settings, address) if settings else None
    print(f"DedupeLens online is starting at {address}")
    print(f"Sign-in: {settings.issuer if settings else 'not set up, so visitors are guests'}")
    print("Keep this window open while you use it. Press Ctrl+C to stop it.")
    app = create_online_app(data_dir / "visitors", names, sign_in, args.proxies, sizes)
    # "Server: uvicorn" would only help someone looking for a way in.
    uvicorn.run(
        app,
        host=args.host,
        port=port,
        log_level="warning",
        server_header=False,
        proxy_headers=False,  # We read them ourselves, more strictly.
        limit_concurrency=200,
    )
    return 0


def run_set_up_sign_in(data_dir: Path) -> int:
    from .api.sign_in import (
        Settings,
        SignIn,
        SignInError,
        WrongSecret,
        save_settings,
        tidy_address,
    )

    print("Copy these from your sign-in service. The README explains where they are.")
    try:
        while True:
            issuer = tidy_address(input("1. Domain (such as yourname.kinde.com): "))
            try:
                SignIn(Settings(issuer, "", ""), "http://127.0.0.1").connect()
                break
            except SignInError as error:
                print(f"   {error}")
                print("   Check the domain and try again, or press Ctrl+C to stop.")
        print(f"   Reached {issuer}")
        while True:
            while not (client_id := input("2. Client ID: ").strip()):
                print("   This cannot be empty.")
            prompt = "3. Client secret (stays hidden; paste once, then Enter): "
            while not (secret := getpass(prompt).strip()):
                print("   Nothing arrived. Paste it again, then press Enter.")
            settings = Settings(issuer, client_id, secret)
            try:
                SignIn(settings, "http://127.0.0.1").check_secret()
                break
            except WrongSecret as error:
                print(f"   {error}.")
                print(f"   The secret you pasted has {len(secret)} characters.")
                print("   Copy both again, and paste each one only once.")
        print("   The client ID and secret work")
    except (EOFError, KeyboardInterrupt):
        raise SignInError("Stopped. Nothing was saved.") from None
    path = save_settings(data_dir, settings)
    print(f"Saved in {path}")
    print("That file holds your secret, so don't share it. Next: dedupelens online")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dedupelens", description="Find duplicate files and clean up safely."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    scan = commands.add_parser("scan", help="scan a folder without changing it")
    scan.add_argument("folder", help="folder to scan")

    commands.add_parser("history", help="list saved scans")

    similar = commands.add_parser(
        "similar", help="find near-duplicate text files and CSV rows"
    )
    similar.add_argument("scan_id", type=int, help="ID shown after a scan")
    similar.add_argument("--all", action="store_true", help="show every pair")
    similar.add_argument(
        "--meaning",
        action="store_true",
        help="also list documents on the same topic (needs download-model)",
    )
    similar.add_argument(
        "--password", action="store_true", help="ask for passwords to open locked files"
    )
    similar.add_argument(
        "--scans", action="store_true", help="read scanned PDFs too (slower)"
    )
    for name in ("document", "row"):
        similar.add_argument(
            f"--{name}-threshold",
            type=similarity_score,
            default=argparse.SUPPRESS,  # Leave it out, so the tuned default is used.
            metavar="0-1",
            help=f"lowest score that counts as a similar {name}",
        )

    commands.add_parser(
        "download-model", help="get the optional AI model for --meaning (91 MB)"
    )

    clean = commands.add_parser("clean", help="preview or run a cleanup")
    clean.add_argument("scan_id", type=int, help="ID shown after a scan")
    clean.add_argument(
        "--quarantine", action="store_true", help="move duplicates after you confirm"
    )

    commands.add_parser("quarantine", help="list files in quarantine")

    restore = commands.add_parser("restore", help="put quarantined files back")
    restore.add_argument("action_id", type=int, nargs="+", help="ID from quarantine")

    web = commands.add_parser("web", help="open the dashboard in your browser")
    source = web.add_mutually_exclusive_group()
    source.add_argument(
        "--demo", action="store_true", help="try it on made-up files, not your own"
    )
    source.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="FOLDER",
        help="folder the dashboard may open; can be repeated (default: your user folder)",
    )
    web.add_argument("--port", type=int, default=8400)
    web.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: 127.0.0.1, so only this computer)",
    )
    web.add_argument("--no-browser", action="store_true", help="do not open a browser")

    online = commands.add_parser(
        "online", help="run a website where each visitor checks their own uploads"
    )
    online.add_argument(
        "--domain",
        action="append",
        metavar="NAME",
        help="address people will use, such as files.example.com; can be repeated "
        "(default: $DEDUPELENS_DOMAIN, or this computer only)",
    )
    online.add_argument("--host", default="127.0.0.1", help="address to listen on")
    online.add_argument("--port", type=int, help="default: $PORT, or 8400")
    online.add_argument(
        "--memory",
        type=int,
        metavar="MB",
        help="stay within this much memory, on a host that keeps files in memory",
    )
    online.add_argument(
        "--proxies",
        type=int,
        choices=range(6),
        default=0,
        help="how many of your host's servers are in front of this one (often 1)",
    )

    commands.add_parser(
        "set-up-sign-in", help="connect the online version to a sign-in service"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI. Returns 0 for success, 1 for a problem, 2 for a bad path."""
    args = build_parser().parse_args(argv)

    # Older Windows consoles cannot show every character. Escape, don't crash.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    try:
        if args.command in ("online", "set-up-sign-in"):
            return run_website(args)
        if args.command == "web":
            open_browser = not args.no_browser
            if args.demo:
                return run_demo(args.host, args.port, open_browser)
            return run_web(
                args.host, args.port, args.allow, open_browser, default_data_dir()
            )
        if args.command == "download-model":
            return run_download_model()
        with Service(default_data_dir()) as service:
            match args.command:
                case "scan":
                    return run_scan(service, args.folder)
                case "history":
                    return run_history(service)
                case "similar":
                    thresholds = {
                        name: value
                        for name, value in vars(args).items()
                        if name.endswith("_threshold")
                    }
                    return run_similar(
                        service,
                        args.scan_id,
                        args.all,
                        args.meaning,
                        args.password,
                        args.scans,
                        thresholds,
                    )
                case "clean":
                    return run_clean(service, args.scan_id, args.quarantine)
                case "quarantine":
                    return run_quarantine(service)
                case "restore":
                    return run_restore(service, args.action_id)
    except NotADirectoryError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    except CleanupError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
