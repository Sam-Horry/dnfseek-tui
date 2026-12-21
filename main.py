"""dnfseek — a Textual TUI wrapper for dnf on Fedora.

The whole app lives in this module: a single ``DnfseekApp`` (plus a thin
``PackageList`` subclass). The companion stylesheet ``main.tcss`` is loaded
via ``App.CSS_PATH`` and styles widgets by their ids (``#options``,
``#input``, ``#left_panel``, ``#right_panel``, ``#spinner``); those ids are
the cross-references noted throughout the comments below.

Run with ``uv run main.py`` (or the installed ``dnfseek`` console script).
A ``sudo -v`` gate runs before the TUI starts (see ``main()``); package
actions later call ``sudo -n``. While the app is in active use a background
keepalive (``_keepalive_sudo``) refreshes the sudo timestamp so the session
does not lapse mid-run (see ``KEEPALIVE_*``); there is still no in-app
reauthentication, so if the timestamp does lapse (system sleep, ``sudo -K``
elsewhere) the next privileged action exits the app for a fresh ``sudo -v``.
"""

import asyncio
import codecs
import heapq
import os
import re
import tempfile
import time
from pathlib import Path
from statistics import mode
from typing import Any, Iterable

from rapidfuzz import process
from rapidfuzz.distance import Indel

from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.geometry import Size
from textual.screen import Screen
from textual.theme import Theme
from textual.timer import Timer
from textual.widgets import (
    Input,
    Static,
    Header,
    Footer,
    OptionList,
    LoadingIndicator,
    RichLog,
    ProgressBar,
)
# ``Option`` is NOT exported from ``textual.widgets`` in textual 8.2.8, so it
# must be imported from the private ``_option_list`` module. Used to build the
# entries of the virtualized left-panel list (see ``_populate_options``).
from textual.widgets._option_list import Option

# On-disk cache of package names, one ``name.arch`` per line. Refreshed from
# ``dnf`` when missing or older than ``CACHE_MAX_AGE`` (see ``update_cache``);
# a fresh cache is read instantly with no subprocess spawn (``_load_cache``).
CACHE_DIR = Path.home() / ".cache" / "dnfseek"
INSTALLED_CACHE = CACHE_DIR / "installed"
AVAILABLE_CACHE = CACHE_DIR / "available"
UPGRADABLE_CACHE = CACHE_DIR / "upgradable"
CACHE_MAX_AGE = 24 * 60 * 60  # 24h, the same freshness threshold as the bash original.

# Persisted selection from the command-palette Theme command; ignored if
# ``TEXTUAL_THEME`` is set in the environment (see ``_load_saved_theme``).
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dnfseek"
THEME_FILE = CONFIG_DIR / "theme"

# Status-bar text shown when no action is running (rendered in ``#options_text``).
DEFAULT_HINT = "Search for a package, and press TAB to switch focus"

# Built-in command-palette entries hidden from the palette (see
# ``get_system_commands``); Theme/Quit/Keys still appear.
HIDDEN_SYSTEM_COMMANDS = {"Screenshot", "Maximize", "Minimize"}

# Sudo keepalive (see ``_keepalive_sudo``): refreshes the cached credential
# with ``sudo -n -v`` every ``KEEPALIVE_INTERVAL`` seconds so the pre-launch
# ``sudo -v`` timestamp doesn't lapse mid-session. 60s sits safely below
# sudo's default 5-minute ``timestamp_timeout``. Refreshing stops once no
# privileged action has run for ``KEEPALIVE_WINDOW`` seconds — an unattended
# app must not hold root indefinitely; after that the next privileged action
# hits the usual expiry path and exits.
KEEPALIVE_INTERVAL = 60.0  # seconds between ``sudo -n -v`` refreshes
KEEPALIVE_WINDOW = 30 * 60.0  # stop refreshing after this long without an action

# Fuzzy-search tuning: cap displayed matches so the per-keystroke OptionList
# rebuild stays cheap (~50ms), and debounce rapid typing before re-ranking.
MAX_RESULTS = 500
FILTER_DEBOUNCE = 0.06  # seconds of quiet before the list is re-filtered

# Lazy full-list loading: above ``LAZY_THRESHOLD`` options (only ever the
# unfiltered full view — filtered results are capped at ``MAX_RESULTS``),
# ``_populate_options`` shows the first ``LAZY_CHUNK`` immediately and
# streams the rest in a background worker so the UI never blocks on the
# cold rebuild of 78k options. Chunks are deliberately small and yield with
# ``asyncio.sleep(0)`` so key presses (including ctrl+c) are serviced between
# them; OptionList's per-option height computation makes large chunks feel
# like a freeze.
LAZY_THRESHOLD = 2000
LAZY_CHUNK = 500
LAZY_PAUSE = 0.0  # yield to the event loop between chunks (no fixed sleep)

# Live dnf5 transaction progress parsing (formats verified against a real
# 5.4.5 capture, see PLAN.md). Downloads stream as
# ``[N/M] <nevra> 100% | speed | size | time`` (no verb); the transaction
# prints ``Running transaction`` then ``[N/M] <Verb> <nevra> 100% | ...`` per
# package op, with "Verify package files"/"Prepare transaction" housekeeping
# steps in between (not package ops). NOTE: dnf5 space-pads the counter to
# the width of M ("[ 3/16]"), so the item regex must tolerate spaces after
# "[" (the user's 7-package downgrade capture showed this). A "Removing"
# step is the shadow op of a
# package the summary already counted (as "Replacing:"/reinstall), so it
# counts toward done. Totals come from the "Transaction Summary:" block on
# stdout, one `` <Verb>:   N package`` line per op category (gettext singular
# and plural).
_PROGRESS_VERBS = frozenset(
    {"Installing", "Upgrading", "Reinstalling", "Downgrading", "Replacing", "Removing"}
)
_PROGRESS_ITEM_RE = re.compile(r"^\[\s*(\d+)\s*/\s*(\d+)\]\s+(\S+)\b")
_PROGRESS_SUMMARY_RE = re.compile(
    r"^\s*(Installing|Reinstalling|Upgrading|Replacing|Removing|Downgrading):"
    r"\s*(\d+)\s+packages?\s*$"
)
# dnf5 progress bars use bare '\r' carriage returns in addition to newlines.
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
# Minimum seconds between progress-bar repaints while dnf output streams in.
PROGRESS_REFRESH_INTERVAL = 0.1


class PackageList(OptionList):
    """Left-panel package list.

    Subclassed to bind ``space`` to select (triggering the info preview),
    ``j``/``k`` for vim-style navigation, and
    to make ``get_content_height`` O(1): every option is a single line (a
    package name, never wrapped, no divider rows), so the content height is
    just the option count. The base implementation sums per-option heights on
    every layout pass — quadratic-ish at ~78k options, which showed up in
    profiling as a multi-second stall per rebuild. (Option selection is what
    drives the info preview in ``on_option_list_option_selected``.)
    """

    BINDINGS = [
        Binding("space", "select", "Select", show=False),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
    ]

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return self.option_count


# Editing chords that ``DnfseekApp.BINDINGS`` overrides with app-level actions
# (ctrl+c/d/e/u/x; ctrl+y is new for install). They are already dead while
# typing (the app bindings are priority=True and win), but keeping them on the
# Input perturbed the Footer: the footer renders ``screen.active_bindings`` in
# dict-insertion order, and the Input's own chords were inserted first, so the
# shown keys were reordered depending on which panel had focus.
HIJACKED_KEYS = {"ctrl+c", "ctrl+d", "ctrl+e", "ctrl+u", "ctrl+x"}


class DnfseekInput(Input, inherit_bindings=False):
    """``#input`` — an Input without the chords hijacked by app-level actions.

    ``inherit_bindings=False`` makes this filtered list fully replace
    ``Input.BINDINGS`` instead of merging with it (a removed key would
    otherwise resurface from the base class).
    """

    BINDINGS = [
        binding
        for binding in Input.BINDINGS
        if not (set(binding.key.split(",")) & HIJACKED_KEYS)
    ]


class DnfseekApp(App):
    """The whole dnfseek TUI: search/browse packages and run dnf actions.

    Layout (ids match ``main.tcss`` rules):
      * ``#options`` — status bar with a hidden ``#spinner`` (``.hidden`` in
        ``main.tcss`` sets ``display: none``) and ``#options_text``.
      * ``#input`` — client-side filter over the in-memory list.
      * ``#left_panel`` — this ``PackageList`` (virtualized OptionList).
      * ``#right_panel`` — info/deps/output preview ``RichLog`` (scrollable).
    """

    CSS_PATH = "main.tcss"
    TITLE = "dnfseek"
    SUB_TITLE = "a TUI dnf wrapper"

    # Key → action_* method (textual convention). Listed in the Footer and in
    # the command palette (see ``get_system_commands``). All dnfseek actions are
    # ctrl+ chords with ``priority=True`` so they fire even while ``#input`` has
    # focus: plain keys would be typed into the field, and the Input widget's
    # own ctrl+a/e/d/u/x/c editing bindings would otherwise win for the same
    # chord. ``ctrl+c`` also overrides Textual's default (help-quit/copy) to quit.
    BINDINGS = [
        Binding("ctrl+u", "upgrade_all", "Upgrade all", priority=True),
        Binding("ctrl+r", "refresh_cache", "Refresh cache", priority=True),
        Binding("ctrl+y", "install", "Install", priority=True),
        Binding("ctrl+x", "remove", "Remove", priority=True),
        Binding("ctrl+e", "reinstall", "Reinstall", priority=True),
        Binding("ctrl+g", "update_package", "Update", priority=True),
        Binding("ctrl+d", "deps", "Show dependencies", priority=True),
        Binding("ctrl+c", "quit", "Quit", priority=True),
    ]

    def __init__(self) -> None:
        super().__init__()
        if (saved_theme := self._load_saved_theme()) is not None:
            self.theme = saved_theme
        # Package-name sets (one ``name.arch`` per entry). Populated from the
        # on-disk cache (``_load_cache``) and refreshed via ``update_cache``.
        self._installed: set[str] = set()
        self._available: set[str] = set()
        self._upgradable: set[str] = set()
        # Per-package in-memory caches of lazy-fetched dnf output.
        self._info_cache: dict[str, str] = {}
        self._deps_cache: dict[str, str] = {}
        # Names with a fetch worker already in flight; prevents duplicate
        # ``dnf info`` / deps spawns when the user re-selects quickly.
        self._pending_fetches: set[str] = set()
        # Currently-selected package (whose info is shown in ``#right_panel``).
        self._active_package: str | None = None
        # Names backing the current view (installed-only OR installed|available),
        # before the live ``#input`` filter is applied (see ``_populate_options``).
        self._view_names: list[str] = []
        # Casefolded twin of ``_view_names``, built once per view change in
        # ``_rebuild_view_names`` — the per-keystroke fuzzy ranker never casefolds.
        self._view_cf: list[str] = []
        # The view mode last requested: "all" | "installed" | "upgradeable"
        # (see ``_rebuild_view_names``).
        self._view_mode = "all"
        self._filter = ""
        # Pending debounce timer for ``on_input_changed`` re-ranking.
        self._filter_timer: Timer | None = None
        # True while a dnf action's status owns ``#options_text`` — keeps
        # ``_populate_options``'s match-count hint from clobbering it.
        self._status_active = False
        # Monotonic timestamp of the last privileged action (stamped at the
        # top of ``_run_dnf``); the sliding anchor for the keepalive window
        # (``KEEPALIVE_WINDOW``). Starts at launch so the window stays bounded
        # even before the first action.
        self._last_sudo_action = time.monotonic()
        # Live transaction progress, parsed from the streamed dnf5 output by
        # ``_parse_progress_line`` (rendered by the ``#options`` progress bar;
        # reset at the start of every ``_sudo_once``). Download-phase numbers
        # are counter-based (``_dl_*``); transaction ``_txn_total`` comes from
        # the "Transaction Summary:" block because the run counter's M
        # includes non-package housekeeping steps.
        self._txn_phase: str | None = None  # None | "download" | "transaction"
        self._txn_done = 0
        self._txn_total: int | None = None
        self._dl_done = 0
        self._dl_total: int | None = None
        # Monotonic timestamp of the last progress-bar repaint (throttled).
        self._last_progress_update = 0.0
        # Cached widget lookups (iterating/streaming output calls these often).
        self._widget_cache: dict[str, Any] = {}
        # True when dnf printed its "Nothing to do." no-op line during the
        # current ``_sudo_once`` (dnf5 exits 0 for no-ops; see ``_run_dnf``).
        self._dnf_noop = False
        # Bumped on every ``_populate_options``; a lazy full-list stream aborts
        # when its captured generation goes stale (see ``_populate_options_lazy``).
        self._populate_generation = 0
        # True while a background cache refresh worker is in flight, and a
        # token so a forced refresh replacing it doesn't clear the flag early.
        self._cache_refreshing = False
        self._cache_refresh_generation = 0
        # Live subprocesses spawned by this app; terminated on quit/unmount and
        # on worker cancellation so dnf/sudo children don't outlive the TUI.
        self._procs: set[asyncio.subprocess.Process] = set()

    def compose(self) -> ComposeResult:
        """Build the widget tree. Widget ids are targeted by ``main.tcss``."""
        yield Header()
        with Horizontal(id="options"):  # styled by the ``#options`` rule (height: 3)
            yield LoadingIndicator(id="spinner", classes="hidden")  # toggled by ``_show_status``/``_hide_status``
            yield Static(DEFAULT_HINT, id="options_text")
            # Live-transaction progress cluster ``<done> [bar] <total>``,
            # unhidden by ``_update_progress_ui`` once dnf reports counts.
            yield Static(id="progress_count", classes="hidden")
            yield ProgressBar(
                id="progress_bar",
                show_percentage=False,
                show_eta=False,
                classes="hidden",
            )
            yield Static(id="progress_total", classes="hidden")

        with Horizontal():
            with Vertical():
                yield DnfseekInput(placeholder="Type Package Name", id="input")
                yield PackageList(id="left_panel", markup=False)
            # Scrollable info/deps/output log (wraps dnf5's wide tables).
            yield RichLog(id="right_panel", wrap=True, markup=False, max_lines=2000)
        yield Footer()

    def _widget(self, selector: str, cls: type[Any]) -> Any:
        """Cached ``query_one`` for widgets that live for the app's lifetime."""
        widget = self._widget_cache.get(selector)
        if widget is None:
            widget = self.query_one(selector, cls)
            self._widget_cache[selector] = widget
        return widget

    def on_mount(self) -> None:
        """Boot straight into "Search all" so the list is never blank."""
        self.theme_changed_signal.subscribe(self, self._save_theme)
        self.styles.scrollbar_visibility = "hidden"
        self._show_panel("Select a package (enter/space) to view its information")
        # Runs ``_show_packages(installed_only=False)`` in a worker; the
        # ``exclusive=True`` group cancels any prior search worker mid-flight.
        self.run_worker(
            self._show_packages(mode="all"),
            name="search-all",
            group="search",
            exclusive=True,
            exit_on_error=False,
        )
        # Refresh the pre-launch sudo timestamp while the app is in use so it
        # doesn't lapse mid-run (see ``_keepalive_sudo``).
        self.run_worker(
            self._keepalive_sudo(),
            name="sudo-keepalive",
            group="keepalive",
            exclusive=True,
            exit_on_error=False,
        )

    def _load_saved_theme(self) -> str | None:
        """Return the persisted theme name, or None to fall back to defaults.

        The ``TEXTUAL_THEME`` env var takes precedence (we then stay hands-off);
        missing/empty file or unknown theme name also yield None.
        """
        if "TEXTUAL_THEME" in os.environ:
            return None
        try:
            saved = THEME_FILE.read_text().strip()
        except OSError:
            return None
        if not saved or self.get_theme(saved) is None:
            return None
        return saved

    def _save_theme(self, theme: Theme) -> None:
        """Persist theme name on change (best-effort: silent on OSError)."""
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            THEME_FILE.write_text(theme.name)
        except OSError:
            pass

    def get_system_commands(self, screen: Screen) -> Iterable[SystemCommand]:
        """Populate the command palette (ctrl+p).

        Filters the built-in commands via ``HIDDEN_SYSTEM_COMMANDS`` (note the
        display-name field is ``command.title``, not ``.name`` — SystemCommand
        is a NamedTuple), then appends the dnfseek actions.
        """
        # keep built-in commands, minus the ones we don't need
        for command in super().get_system_commands(screen):
            if command.title not in HIDDEN_SYSTEM_COMMANDS:
                yield command
        # custom commands
        yield SystemCommand(
            "Upgrade all", "Upgrade all packages with dnf", self.upgrade_all
        )
        yield SystemCommand(
            "Refresh cache", "Refresh the dnf package cache", self.refresh_cache
        )
        yield SystemCommand(
            "Search all", "Search all available packages", self.search_all
        )
        yield SystemCommand(
            "Search installed", "Search installed packages", self.search_installed
        )
        yield SystemCommand(
            "Search upgradeable", "Search upgradeable packages", self.search_upgradable
        )
        yield SystemCommand(
            "Install package", "Install the highlighted package with dnf",
            self.action_install,
        )
        yield SystemCommand(
            "Remove package", "Remove the highlighted package with dnf",
            self.action_remove,
        )
        yield SystemCommand(
            "Reinstall package", "Reinstall the highlighted package with dnf",
            self.action_reinstall,
        )
        yield SystemCommand(
            "Update package", "Update the highlighted package with dnf",
            self.action_update_package,
        )
        yield SystemCommand(
            "Show dependencies", "Show dependencies of the highlighted package",
            self.action_deps,
        )

    async def _spawn(self, *args: str) -> asyncio.subprocess.Process:
        """Spawn a PIPEd subprocess and track it for shutdown/cancellation."""
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._procs.add(process)
        return process

    @staticmethod
    def _terminate(process: asyncio.subprocess.Process) -> None:
        """Terminate a child process if it is still running (best-effort)."""
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass

    def _terminate_processes(self) -> None:
        """Terminate every tracked child process (app quit/unmount)."""
        for process in list(self._procs):
            self._terminate(process)

    async def _communicate(self, *args: str) -> tuple[int, bytes, bytes]:
        """Run a PIPEd subprocess to completion; kill it if the worker is cancelled.

        Returns ``(returncode, stdout, stderr)``. On ``CancelledError`` the child
        is terminated so cancelling a worker (view switch, forced refresh, app
        quit) doesn't leave a detached dnf/sudo process running.
        """
        process = await self._spawn(*args)
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            self._terminate(process)
            raise
        finally:
            self._procs.discard(process)
        return process.returncode or 0, stdout, stderr

    async def _dnf_list(self, args: list[str]) -> str | None:
        """Run an unprivileged ``dnf -q`` and return its stdout, or None on failure.

        Used to populate the cache (installed/available/upgradable). stdout/stderr
        are always PIPed — children must never write to the TUI terminal.
        """
        returncode, stdout, _ = await self._communicate("dnf", "-q", *args)
        if returncode != 0:
            return None
        return stdout.decode()

    @staticmethod
    def _parse_dnf_list(output: str) -> list[str]:
        """Extract package names from ``dnf list`` output.

        Each data row is ``<name>.<arch>  <version>  <repo>``. The
        ``re.search(r"[0-9.-]", parts[1])`` check discriminates real data rows
        (whose 2nd field is a version with digits/dots/dashes) from the two
        header rows ``Installed Packages`` / ``Available Packages``.
        """
        names = []
        for line in output.splitlines():
            parts = line.split()
            if len(parts) >= 3 and re.search(r"[0-9.-]", parts[1]):
                names.append(parts[0])
        return names

    @staticmethod
    def _parse_repoquery_set(output: str) -> list[str]:
        """Extract ``name.arch`` tokens from ``dnf repoquery`` output.

        Keeps only single tokens containing a ``.`` (arch separator) — this
        discards empty lines and any unexpected multi-word rows.
        """
        names = []
        for line in output.splitlines():
            token = line.strip()
            if token and "." in token and " " not in token:
                names.append(token)
        return names

    @staticmethod
    def _write_cache_sync(path: Path, names: list[str]) -> None:
        """Atomically write the cache file: mkstemp → os.replace (blocking).

        Writing to a temp file in ``CACHE_DIR`` and renaming avoids a
        half-written cache being read by a concurrent ``_load_cache``.
        """
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE_DIR)
        try:
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(names))
                f.write("\n")
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    async def _write_cache(self, path: Path, names: list[str]) -> None:
        """Write the cache file off the event loop (see ``_write_cache_sync``)."""
        await asyncio.to_thread(self._write_cache_sync, path, names)

    def _load_cache(self) -> None:
        """Read any existing cache files into the in-memory sets (instant)."""
        if INSTALLED_CACHE.exists():
            self._installed = set(INSTALLED_CACHE.read_text().split())
        if AVAILABLE_CACHE.exists():
            self._available = set(AVAILABLE_CACHE.read_text().split())
        if UPGRADABLE_CACHE.exists():
            self._upgradable = set(UPGRADABLE_CACHE.read_text().split())

    def _cache_is_stale(self) -> bool:
        """True if any cache file is missing or older than ``CACHE_MAX_AGE``."""
        for path in (INSTALLED_CACHE, AVAILABLE_CACHE, UPGRADABLE_CACHE):
            if not path.exists():
                return True
            if time.time() - path.stat().st_mtime > CACHE_MAX_AGE:
                return True
        return False

    async def update_cache(self) -> None:
        """Refresh all three cache files from dnf and repopulate the list.

        Runs the three fetches concurrently with ``asyncio.gather``. The
        available-list fetch carries ``--setopt=gpgcheck=1 --setopt=repo_gpgcheck=1``
        (mirrors a plain ``dnf install``). Upgradable names come from
        ``dnf repoquery --upgrades`` (parsed by ``_parse_repoquery_set``) rather
        than a separate ``dnf list``, giving a clean ``name.arch`` set directly.
        The upgradable query carries ``--refresh`` because it runs unprivileged
        (user cache) while package actions run via sudo (root cache): without
        it, newly published updates can be visible here but still absent from
        the root cache a ``sudo dnf upgrade`` would resolve against.
        """
        self.notify("Refreshing package lists...", timeout=2)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        installed, available, upgradable = await asyncio.gather(
            self._dnf_list(["list", "--installed"]),
            self._dnf_list(
                ["-y", "--setopt=gpgcheck=1", "--setopt=repo_gpgcheck=1",
                 "list", "--available"]
            ),
            self._dnf_list(
                ["--refresh", "repoquery", "--upgrades",
                 "--queryformat", "%{name}.%{arch}\n"]
            ),
        )
        if installed is None or available is None:
            self.notify("Failed to refresh package lists", severity="error")
            return
        installed_names = self._parse_dnf_list(installed)
        available_names = self._parse_dnf_list(available)
        upgradable_names = self._parse_repoquery_set(upgradable) if upgradable else []
        await asyncio.gather(
            self._write_cache(INSTALLED_CACHE, installed_names),
            self._write_cache(AVAILABLE_CACHE, available_names),
            self._write_cache(UPGRADABLE_CACHE, upgradable_names),
        )
        new_installed = set(installed_names)
        new_available = set(available_names)
        new_upgradable = set(upgradable_names)
        changed = (
            new_installed != self._installed
            or new_available != self._available
            or new_upgradable != self._upgradable
        )
        self._installed = new_installed
        self._available = new_available
        self._upgradable = new_upgradable
        if changed:
            self._rebuild_view_names(self._view_mode)
            self._populate_options()
        self.notify("Package lists refreshed", severity="information")

    def _ensure_cache_loaded(self) -> None:
        """Read the disk cache into memory if nothing is loaded yet."""
        if not self._installed and not self._available:
            self._load_cache()

    def _start_cache_refresh(self, force: bool = False) -> None:
        """Start a background cache refresh (single-flight unless ``force``).

        Never awaited by view switches: cached data is shown immediately and
        the list is re-rendered when the refresh finishes. Runs in the
        ``"cache"`` worker group so switching views doesn't cancel it.
        """
        if self._cache_refreshing and not force:
            return
        self._cache_refresh_generation += 1
        generation = self._cache_refresh_generation
        self._cache_refreshing = True

        async def runner() -> None:
            try:
                await self.update_cache()
            finally:
                if generation == self._cache_refresh_generation:
                    self._cache_refreshing = False

        self.run_worker(
            runner(),
            name="refresh-cache",
            group="cache",
            exclusive=True,
            exit_on_error=False,
        )

    async def refresh_cache(self) -> None:
        """Command-palette entry point for "Refresh cache"."""
        self._start_cache_refresh(force=True)

    def action_refresh_cache(self) -> None:
        """``r`` key handler — same worker as the palette entry."""
        self._start_cache_refresh(force=True)

    def _rebuild_view_names(self, mode: str) -> None:
        """Set ``_view_names`` (and its casefolded twin ``_view_cf``) from the
        current package sets. Called on view switches and after install/remove
        mutations so the ranked list always reflects ``_installed``/``_available``/``_upgradeable``.
        """
        self._view_mode = mode
        if mode == "installed":
            names = sorted(self._installed)
        elif mode == "upgradable":
            names = sorted(self._upgradable)
        else:
            names = sorted(self._available | self._installed)
        self._view_names = names
        self._view_cf = [name.casefold() for name in names]

    def _match_names(self, query: str) -> tuple[list[str], int]:
        """Rank ``_view_names`` against ``query``, best first, capped at ``MAX_RESULTS``.

        Case-insensitive, over the precomputed ``_view_cf`` (no per-keystroke
        casefolding). Matches are tiered fzf-style: prefix matches first, then
        word-boundary matches (previous char not alphanumeric), then plain
        substrings; within a tier, shorter names win (alphabetical tiebreak),
        with a bonus when the match ends on a boundary — so "zlib" ranks
        ``zlib-ng`` above ``zlibrary``. When the tiers exhaust the budget,
        the remainder is filled with fuzzy subsequence matches (rapidfuzz
        Indel/LCS scorer, then verified to actually contain the query in
        order), so out-of-order queries like "frefx" still surface
        ``firefox``.

        Returns ``(names, match_count)`` — the substring-match count drives
        the "top N of M" status hint and can exceed ``len(names)`` when capped.
        """
        if not query:
            return self._view_names, len(self._view_names)
        needle = query.casefold()
        names, candidates = self._view_names, self._view_cf
        prefix, boundary, substring = [], [], []
        for i, candidate in enumerate(candidates):
            pos = candidate.find(needle)
            if pos < 0:
                continue
            if pos == 0:
                prefix.append(i)
            elif not candidate[pos - 1].isalnum():
                boundary.append(i)
            else:
                substring.append(i)
        match_count = len(prefix) + len(boundary) + len(substring)

        def prefix_key(i: int) -> tuple[int, int, str]:
            rest = candidates[i][len(needle):]
            ends_on_boundary = not rest or not rest[0].isalnum()
            return (0 if ends_on_boundary else 1, len(candidates[i]), candidates[i])

        def tier_key(i: int) -> tuple[int, str]:
            return (len(candidates[i]), candidates[i])

        matched: list[int] = []
        budget = MAX_RESULTS
        for tier, key in ((prefix, prefix_key), (boundary, tier_key), (substring, tier_key)):
            if not tier or not budget:
                continue
            take = heapq.nsmallest(budget, tier, key=key)
            matched.extend(take)
            budget -= len(take)
        if budget:
            already = set(matched)
            results = process.extract(
                needle,
                candidates,
                scorer=Indel.normalized_similarity,
                score_cutoff=0.3,
                limit=max(budget * 10, 5000),
            )
            for _, _, i in results:
                if i in already:
                    continue
                candidate = candidates[i]
                pos = -1
                for char in needle:
                    pos = candidate.find(char, pos + 1)
                    if pos == -1:
                        break
                else:
                    matched.append(i)
                    if len(matched) == MAX_RESULTS:
                        break
        return [names[i] for i in matched], match_count

    def _populate_options(self) -> None:
        """Rebuild ``#left_panel`` from ``_view_names`` ranked against the filter.

        Ranking is purely client-side fuzzy matching (``_match_names``) over the
        in-memory list — no dnf calls — capped at ``MAX_RESULTS`` so the
        per-keystroke OptionList rebuild stays cheap. Glyph precedence is ⬆️
        (upgradable) over ✅ (installed) — a package can be both installed and
        have an upgrade available. When filtered, ``#options_text`` shows a
        match-count hint unless a dnf action's status owns it
        (``_status_active``).

        Oversized result sets (the unfiltered full view) are lazy: the first
        ``LAZY_CHUNK`` renders synchronously, the rest streams in via
        ``_populate_options_lazy``. Every call bumps ``_populate_generation``,
        which aborts any stream still in flight.
        """
        names, match_count = self._match_names(self._filter)
        self._populate_generation += 1
        left = self._widget("#left_panel", OptionList)
        if len(names) > LAZY_THRESHOLD:
            left.set_options([self._make_option(n) for n in names[:LAZY_CHUNK]])
            left.highlighted = 0
            self.run_worker(
                self._populate_options_lazy(names, self._populate_generation),
                name="populate",
                group="populate",
                exclusive=True,
                exit_on_error=False,
            )
        else:
            options = [self._make_option(n) for n in names]
            left.set_options(options)
            if options:
                left.highlighted = 0
        if not self._status_active:
            hint = DEFAULT_HINT
            if self._filter:
                if not names:
                    hint = f'No matches for "{self._filter}"'
                elif match_count > len(names):
                    hint = (
                        f"Top {len(names)} of {match_count} matches — "
                        "keep typing to narrow"
                    )
                else:
                    hint = f"{len(names)} matches"
            elif self._cache_refreshing and not names:
                hint = "Refreshing package lists..."
            self._widget("#options_text", Static).update(hint)

    def _make_option(self, name: str) -> Option:
        """Build one OptionList entry with its installed/upgradable marker."""
        if name in self._upgradable:
            label = f"⬆️ {name}"
        elif name in self._installed:
            label = f"✅ {name}"
        else:
            label = name
        return Option(label, id=name)

    async def _populate_options_lazy(
        self, names: list[str], generation: int
    ) -> None:
        """Stream the full view into ``#left_panel`` in background chunks.

        The first ``LAZY_CHUNK`` was already set by ``_populate_options``;
        this builds and appends the rest ``LAZY_CHUNK`` at a time, yielding to
        the event loop between chunks so input stays responsive. A stale
        ``generation`` (any newer ``_populate_options`` — a keystroke filter,
        view switch, or cache refresh) aborts the stream; that newer populate
        has already replaced the list.
        """
        left = self._widget("#left_panel", OptionList)
        for start in range(LAZY_CHUNK, len(names), LAZY_CHUNK):
            if generation != self._populate_generation:
                return
            await asyncio.sleep(LAZY_PAUSE)
            if generation != self._populate_generation:
                return
            left.add_options(
                [self._make_option(n) for n in names[start:start + LAZY_CHUNK]]
            )

    async def search_all(self) -> None:
        """Command-palette "Search all" — installed | available."""
        self.run_worker(
            self._show_packages(mode="all"),
            name="search-all",
            group="search",
            exclusive=True,
            exit_on_error=False,
        )

    async def search_installed(self) -> None:
        """Command-palette "Search installed" — installed only."""
        self.run_worker(
            self._show_packages(mode="installed"),
            name="show-installed",
            group="search",
            exclusive=True,
            exit_on_error=False,
        )

    async def search_upgradable(self) -> None:
        """Command-palette "Search upgradable" - packages with updates only"""
        self.run_worker(
            self._show_packages(mode="upgradable"),
            name="search-upgradable",
            group="search",
            exclusive=True,
            exit_on_error=False,
        )

    async def _show_packages(self, mode: str) -> None:
        """Render the view from cached data immediately; refresh in background.

        A stale (or missing) cache no longer blocks the first render: whatever
        is on disk is shown right away, and ``update_cache`` runs in its own
        ``"cache"`` worker, re-rendering when it finishes.
        """
        self._ensure_cache_loaded()
        if self._cache_is_stale():
            self._start_cache_refresh()
        self._rebuild_view_names(mode)
        self._filter = ""
        self._widget("#input", Input).value = ""
        self._populate_options()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Debounced re-rank for ``#input``.

        The ``event.value == self._filter`` guard skips redundant work (textual
        re-emits Changed on focus even when the value didn't change). The rank
        + OptionList rebuild takes ~100ms, so rapid typing is debounced via
        ``FILTER_DEBOUNCE`` rather than re-ranking on every keystroke.
        """
        if event.input.id != "input":
            return
        if event.value == self._filter:
            return
        self._filter = event.value
        if self._filter_timer is not None:
            self._filter_timer.stop()
        self._filter_timer = self.set_timer(FILTER_DEBOUNCE, self._populate_options)

    def _selected_package(self) -> str | None:
        """Return the highlighted package's id (its ``name.arch``), or None."""
        option = self._widget("#left_panel", OptionList).highlighted_option
        return option.id if option is not None else None

    def _format_info(self, name: str, content: str) -> str:
        """Append the contextual Actions footer to a block of info/deps text.

        The footer varies by installed state and gains a ⬆️ line when an
        upgrade is available. Keys are shown as ``^`` chords to match the
        app-level ``ctrl+`` bindings (^y = ctrl+y install). (Footer will be
        replaced by tab labels per PLAN.md.)
        """
        if name in self._installed:
            actions = "^x Remove | ^e Reinstall | ^g Update | ^d Dependencies"
        else:
            actions = "^y Install | ^d Dependencies"
        suffix = "\n⬆️ Update available" if name in self._upgradable else ""
        return f"{content}\n\n── Actions ──\n{actions}{suffix}"

    def on_option_list_option_selected(
        self, event: OptionList.OptionSelected
    ) -> None:
        """Show info for the selected package in ``#right_panel`` (lazy + cached).

        Cache hit → instant render. In-flight fetch → no-op until the worker
        resolves and updates the panel. Otherwise kick a worker via
        ``_fetch_package_info`` and mark the name as pending.
        """
        name = event.option_id
        if name is None:
            return
        self._active_package = name
        if name in self._info_cache:
            if not self._status_active:
                self._show_panel(self._format_info(name, self._info_cache[name]))
            return
        if name in self._pending_fetches:
            return
        self._pending_fetches.add(name)
        if not self._status_active:
            self._show_panel(f"Fetching info for {name}...")
        self.run_worker(
            self._fetch_package_info(name),
            name=f"info-{name}",
            group="info",
            exit_on_error=False,
        )

    async def _fetch_package_info(self, name: str) -> None:
        """Lazy ``dnf info`` → ``_info_cache``, rendered only if still active.

        ``dnf info`` is unprivileged (no sudo). We filter to 7 keys
        (Name/Summary/Version/Release/Size/URL/Description) rather than render
        the full output — see PLAN.md bundle 3 for the proposed full-output tab.
        The ``name == self._active_package`` guard avoids clobbering the panel
        if the user selected a different package while this fetch ran, and the
        ``not _status_active`` guard keeps a late render from splicing itself
        into a dnf action's streaming log (the action's completion path
        re-renders the panel when it ends).
        """
        try:
            returncode, stdout, _ = await self._communicate("dnf", "info", name)
        finally:
            self._pending_fetches.discard(name)
        if returncode != 0:
            return
        lines = [
            line.strip()
            for line in stdout.decode().splitlines()
            if re.match(r"^(Name|Summary|Version|Release|Size|URL|Description)", line.strip())
        ]
        info = "\n".join(lines)
        self._info_cache[name] = info
        if name == self._active_package and not self._status_active:
            self._show_panel(self._format_info(name, info))

    def action_install(self) -> None:
        """``i`` — install the highlighted package via ``dnf install``.

        The four package actions share a shape: guard (no selection / wrong
        state) → notify → spawn ``_run_dnf`` in a ``group="dnf"`` exclusive
        worker. ``installed="add"|"remove"|None`` tells ``_run_dnf`` which
        ``_mark_*`` helper to run on success so the in-memory + disk caches
        stay consistent.
        """
        name = self._selected_package()
        if name is None:
            self.notify("No package selected", severity="warning")
            return
        if name in self._installed:
            self.notify(f"{name} is already installed", severity="warning")
            return
        self.notify(f"Installing {name}...", timeout=2)
        self.run_worker(
            self._run_dnf(
                ["dnf", "install", "-y", name],
                success_msg=f"Installed: {name}",
                name=name,
                installed="add",
            ),
            name=f"install-{name}",
            group="dnf",
            exclusive=True,
            exit_on_error=False,
        )

    def action_remove(self) -> None:
        """``x`` — remove an installed package via ``dnf remove``."""
        name = self._selected_package()
        if name is None:
            self.notify("No package selected", severity="warning")
            return
        if name not in self._installed:
            self.notify(f"{name} is not installed", severity="warning")
            return
        self.notify(f"Removing {name}...", timeout=2)
        self.run_worker(
            self._run_dnf(
                ["dnf", "remove", "-y", name],
                success_msg=f"Removed: {name}",
                name=name,
                installed="remove",
            ),
            name=f"remove-{name}",
            group="dnf",
            exclusive=True,
            exit_on_error=False,
        )

    def action_reinstall(self) -> None:
        """``e`` — reinstall an installed package (no cache-set change → installed=None)."""
        name = self._selected_package()
        if name is None:
            self.notify("No package selected", severity="warning")
            return
        if name not in self._installed:
            self.notify(f"{name} is not installed", severity="warning")
            return
        self.notify(f"Reinstalling {name}...", timeout=2)
        self.run_worker(
            self._run_dnf(
                ["dnf", "reinstall", "-y", name],
                success_msg=f"Reinstalled: {name}",
                name=name,
            ),
            name=f"reinstall-{name}",
            group="dnf",
            exclusive=True,
            exit_on_error=False,
        )

    def action_update_package(self) -> None:
        """``g`` — upgrade one installed package via ``dnf --refresh upgrade``.

        The ``--refresh`` makes the privileged dnf re-check repo metadata
        instead of trusting root's cache, which can predate the package
        versions the (unprivileged) upgradable cache was built from — the
        "markers say update, dnf says nothing to do" bug. Guards on
        ``self._upgradable`` (loaded by ``update_cache``) to refuse packages
        with no pending upgrade. ``_upgradable`` may be empty if the cache
        wasn't refreshed yet, in which case the guard is skipped.
        """
        name = self._selected_package()
        if name is None:
            self.notify("No package selected", severity="warning")
            return
        if name not in self._installed:
            self.notify(f"{name} is not installed", severity="warning")
            return
        if self._upgradable and name not in self._upgradable:
            self.notify(f"{name} is already up to date", severity="warning")
            return
        self.notify(f"Updating {name}...", timeout=2)
        self.run_worker(
            self._run_dnf(
                ["dnf", "--refresh", "upgrade", "-y", name],
                success_msg=f"Updated: {name}",
                name=name,
                installed="upgrade",
            ),
            name=f"update-{name}",
            group="dnf",
            exclusive=True,
            exit_on_error=False,
        )

    def action_deps(self) -> None:
        """``d`` — show ``dnf repoquery --requires`` for the highlighted package.

        Cache-first into ``_deps_cache``; otherwise spawn ``_fetch_deps`` in
        the ``"info"`` worker group. Output is rendered through
        ``_format_info`` to reuse the Actions footer.
        """
        name = self._selected_package()
        if name is None:
            self.notify("No package selected", severity="warning")
            return
        if name in self._deps_cache:
            self._show_panel(self._format_info(name, self._deps_cache[name]))
            return
        self._show_panel(f"Fetching dependencies for {name}...")
        self.run_worker(
            self._fetch_deps(name),
            name=f"deps-{name}",
            group="info",
            exit_on_error=False,
        )

    async def _fetch_deps(self, name: str) -> None:
        """Fetch and cache a package's requirements (unprivileged repoquery)."""
        returncode, stdout, _ = await self._communicate(
            "dnf", "repoquery", "--requires", name
        )
        if returncode != 0:
            self._show_panel(f"Could not fetch dependencies for {name}")
            self.notify(f"Could not fetch dependencies for {name}", severity="error")
            return
        deps = [line.strip() for line in stdout.decode().splitlines() if line.strip()]
        text = "\n".join(deps) if deps else "No dependencies"
        self._deps_cache[name] = text
        self._show_panel(self._format_info(name, text))

    def _restore_package_info(self, name: str) -> None:
        """Re-show info for a package after a dnf action mutated state.

        Cache hit → render immediately; a fetch already in flight is left to
        render on completion; otherwise kick a fresh ``dnf info`` fetch (the
        cached entry was just invalidated by ``_mark_*``).
        """
        self._active_package = name
        if name in self._info_cache:
            self._show_panel(self._format_info(name, self._info_cache[name]))
        elif name in self._pending_fetches:
            return
        else:
            self.run_worker(
                self._fetch_package_info(name),
                name=f"info-{name}",
                group="info",
                exit_on_error=False,
            )

    def _start_cache_sync(
        self,
        *,
        installed: bool = False,
        available: bool = False,
        upgradable: bool = False,
    ) -> None:
        """Persist only the cache files whose in-memory sets changed."""
        if not (installed or available or upgradable):
            return
        self.run_worker(
            self._sync_cache_files(
                installed=installed,
                available=available,
                upgradable=upgradable,
            ),
            name="cache-sync",
            group="cache",
            exclusive=True,
            exit_on_error=False,
        )

    def _mark_installed(self, name: str) -> None:
        """Move ``name`` from available→installed, drop stale caches, persist.

        Also drops the entry from ``_upgradable`` (a just-installed package is
        current by definition) and rewrites only the cache files that changed.
        """
        installed_changed = name not in self._installed
        available_changed = name in self._available
        upgradable_changed = name in self._upgradable
        self._installed.add(name)
        self._available.discard(name)
        self._upgradable.discard(name)
        self._info_cache.pop(name, None)
        self._deps_cache.pop(name, None)
        self._rebuild_view_names(self._view_mode)
        self._populate_options()
        self._start_cache_sync(
            installed=installed_changed,
            available=available_changed,
            upgradable=upgradable_changed,
        )

    def _mark_removed(self, name: str) -> None:
        """Move ``name`` from installed→available; mirror ``_mark_installed``."""
        installed_changed = name in self._installed
        available_changed = name not in self._available
        upgradable_changed = name in self._upgradable
        self._installed.discard(name)
        self._available.add(name)
        self._upgradable.discard(name)
        self._info_cache.pop(name, None)
        self._deps_cache.pop(name, None)
        self._rebuild_view_names(self._view_mode)
        self._populate_options()
        self._start_cache_sync(
            installed=installed_changed,
            available=available_changed,
            upgradable=upgradable_changed,
        )

    def _mark_upgraded(self, name: str) -> None:
        """Drop ``name`` from ``_upgradable`` and invalidate its cached info.

        The package stays installed, so installed/available sets are
        untouched; only the upgradable cache file needs rewriting (and only
        when the set actually changed).
        """
        upgradable_changed = name in self._upgradable
        self._upgradable.discard(name)
        self._info_cache.pop(name, None)
        self._deps_cache.pop(name, None)
        self._rebuild_view_names(self._view_mode)
        self._populate_options()
        self._start_cache_sync(upgradable=upgradable_changed)

    async def _sync_after_upgrade_all(self) -> None:
        """Post-upgrade-all state sync (the ⬆️-markers-stay-stale bug fix).

        ``dnf upgrade -y`` reports progress but, on success, previously did
        NOT touch any app state — markers, the upgradable view and cached
        info all stayed stale. This syncs: snapshot the pending set, clear
        it, invalidate info/deps caches for those packages (a cache hit
        would otherwise render old versions), re-render instantly, then
        re-check the upgradable set in the background to re-add anything dnf
        skipped or that became pending meanwhile (repoquery is the ground
        truth — ``upgrade -y`` can leave stragglers). Restoring the selected
        package's info panel is owned by ``_run_dnf`` (it must happen after
        ``_hide_status``).
        """
        pending = set(self._upgradable)
        self._upgradable.clear()
        for name in pending:
            self._info_cache.pop(name, None)
            self._deps_cache.pop(name, None)
        self._rebuild_view_names(self._view_mode)
        self._populate_options()
        output = await self._dnf_list(
            ["--refresh", "repoquery", "--upgrades",
             "--queryformat", "%{name}.%{arch}\n"]
        )
        remaining_names = self._parse_repoquery_set(output) if output else []
        if remaining_names:
            self._upgradable |= set(remaining_names)
            self._rebuild_view_names(self._view_mode)
            self._populate_options()
            self.notify(
                f"{len(remaining_names)} package(s) still have pending updates",
                severity="warning",
            )
        await self._write_cache(UPGRADABLE_CACHE, remaining_names)

    async def _sync_cache_files(
        self,
        *,
        installed: bool = True,
        available: bool = True,
        upgradable: bool = True,
    ) -> None:
        """Rewrite the requested cache files from the in-memory sets."""
        writes = []
        if installed:
            writes.append(
                self._write_cache(INSTALLED_CACHE, sorted(self._installed))
            )
        if available:
            writes.append(
                self._write_cache(AVAILABLE_CACHE, sorted(self._available))
            )
        if upgradable:
            writes.append(
                self._write_cache(UPGRADABLE_CACHE, sorted(self._upgradable))
            )
        if writes:
            await asyncio.gather(*writes)

    def _start_upgrade(self) -> None:
        """Shared body of upgrade_all / action_upgrade_all.

        Kicks the privileged ``dnf --refresh upgrade -y``.
        """
        self.notify("Upgrading all packages...", timeout=2)
        self.run_worker(
            self._run_dnf(
                ["dnf", "--refresh", "upgrade", "-y"],
                success_msg="All packages upgraded!",
                installed="upgrade_all",
            ),
            name="upgrade_all",
            group="dnf",
            exclusive=True,
            exit_on_error=False,
        )

    async def upgrade_all(self) -> None:
        """Command-palette "Upgrade all" (routes through ``_start_upgrade``)."""
        self._start_upgrade()

    def action_upgrade_all(self) -> None:
        """``u`` key handler (routes through ``_start_upgrade``)."""
        self._start_upgrade()

    async def _run_dnf(
        self,
        args: list[str],
        success_msg: str = "Command completed successfully",
        name: str | None = None,
        installed: str | None = None,
    ) -> None:
        """Drive a privileged dnf action end-to-end: status → sudo → result.

        Also stamps ``_last_sudo_action`` — the sliding anchor that keeps the
        sudo keepalive (``_keepalive_sudo``) refreshing while the app sees use.

        Three branches after ``_sudo_once`` returns:
          * sudo expired (``sudo -n`` reports "a password is required" /
            "no password was provided") → notify + ``self.exit(result=...)``,
            which ``main()`` prints to stderr after the TUI restores the
            terminal. There is no in-app reauth path.
          * returncode 0 → notify success, then apply the post-transaction
            cache-set mutation: ``installed="add"|"remove"|"upgrade"`` runs
            the matching ``_mark_*`` helper for ``name``; ``"upgrade_all"``
            runs the full ``_sync_after_upgrade_all`` sync; ``name`` alone
            just marks the info panel for restore. The restore itself runs
            AFTER ``_hide_status`` — an in-flight info fetch whose completion
            render is suppressed while ``_status_active`` would otherwise
            leave the panel on the dnf transcript. A returncode-0 no-op
            (dnf printed ``Nothing to do.``, e.g. because root's metadata
            cache predates the update) instead notifies "already up to date"
            and applies no cache-set mutation.
          * non-zero → surface the last 10 stderr lines in ``#right_panel``
            and classify the common dnf messages (already installed /
            already latest / nothing-to-do) into friendlier notifications.
        """
        self._last_sudo_action = time.monotonic()
        self._show_status(self._action_status(args, name))
        restore_name: str | None = None
        try:
            self._show_panel(f"Running: {' '.join(args)}")
            returncode, stderr = await self._sudo_once(args)
            if returncode != 0 and (
                b"a password is required" in stderr.lower()
                or b"no password was provided" in stderr.lower()
            ):
                self.notify(
                    "Sudo session expired — please restart dnfseek",
                    severity="error",
                )
                self.exit(
                    result="dnfseek: sudo session expired. "
                    "Re-run the app to reauthenticate."
                )
                return
            if returncode == 0:
                if self._dnf_noop:
                    # dnf5 exits 0 on "Nothing to do.": report it honestly and
                    # skip the cache-set mutation so markers stay in place
                    # until a refresh establishes the real state.
                    if installed == "upgrade" and name is not None:
                        self.notify(f"{name} is already up to date", severity="warning")
                    elif installed == "upgrade_all":
                        self.notify("Packages are already up to date", severity="warning")
                    else:
                        self.notify("dnf reported nothing to do", severity="warning")
                    restore_name = name if name is not None else self._active_package
                else:
                    self.notify(success_msg, timeout=2, severity="information")
                    if installed == "add" and name is not None:
                        self._mark_installed(name)
                        restore_name = name
                    elif installed == "remove" and name is not None:
                        self._mark_removed(name)
                        restore_name = name
                    elif installed == "upgrade" and name is not None:
                        self._mark_upgraded(name)
                        restore_name = name
                    elif installed == "upgrade_all":
                        await self._sync_after_upgrade_all()
                        restore_name = self._active_package
                    elif name is not None:
                        restore_name = name
            else:
                stderr_text = stderr.decode(errors="replace")
                error_text = stderr_text.lower()
                if stderr:
                    error_lines = stderr_text.splitlines()[-10:]
                    self._show_panel("\n".join(error_lines))
                if "already installed" in error_text:
                    self.notify(
                        f"{name or 'Package'} is already installed", severity="warning"
                    )
                elif "already the latest" in error_text or "nothing to do" in error_text:
                    self.notify(
                        f"{name or 'Packages'} are already up to date",
                        severity="warning",
                    )
                else:
                    self.notify(
                        f"Command failed (error code {returncode})",
                        severity="error",
                    )
        finally:
            self._hide_status()
        if restore_name is not None:
            self._restore_package_info(restore_name)

    async def _sudo_once(self, args: list[str]) -> tuple[int, bytes]:
        """Run ``sudo -n <cmd> ...`` once, streaming both pipes to ``#right_panel``.

        Non-interactive sudo (validated up front by ``main()``'s ``sudo -v``).
        stdout AND stderr are drained concurrently into the panel log — every
        line is appended (full transcript, scrollback preserved). stderr is
        streamed live rather than read once at the end because dnf5 >= 5.2
        prints its live progress bars to stderr (dnf5 PR #1641); concurrent
        drains also keep either pipe's buffering from deadlocking the other.
        Every clean line goes through ``_handle_stream_line``. sudo-expiry
        messages are matched case-insensitively against the raw **bytes**
        (``stderr.lower()`` in ``_run_dnf``) rather than decoded text, which is
        why the return value keeps stderr as bytes. Returns
        ``(returncode, stderr_bytes)``; ``returncode or 0`` coerces the ``None``
        that ``create_subprocess_exec`` can leave behind before wait().
        """
        process = await self._spawn("sudo", "-n", *args)
        self._txn_phase = None
        self._txn_done = 0
        self._txn_total = None
        self._dl_done = 0
        self._dl_total = None
        self._dnf_noop = False
        self._last_progress_update = 0.0

        async def drain(stream) -> bytes:
            chunks: list[bytes] = []
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            pending = ""

            def feed(text: str) -> None:
                nonlocal pending
                pending += text
                parts = _LINE_SPLIT_RE.split(pending)
                pending = parts.pop()
                for part in parts:
                    line = part.strip()
                    if line:
                        self._handle_stream_line(line)

            async for chunk in stream:
                chunks.append(chunk)
                feed(decoder.decode(chunk))
            feed(decoder.decode(b"", final=True))
            trailing = pending.strip()
            if trailing:
                self._handle_stream_line(trailing)
            return b"".join(chunks)

        stderr_task = asyncio.create_task(drain(process.stderr))
        try:
            await drain(process.stdout)
            stderr = await stderr_task
            await process.wait()
        except asyncio.CancelledError:
            stderr_task.cancel()
            self._terminate(process)
            raise
        finally:
            self._procs.discard(process)
        return process.returncode or 0, stderr

    async def _keepalive_sudo(self) -> None:
        """Refresh the cached sudo credential while the app is in active use.

        Sudo's default ``timestamp_type=tty`` scopes the pre-launch ``sudo -v``
        credential to this terminal; ``sudo -n -v`` re-validates it without
        prompting and extends the timeout, so a session in active use never
        lapses mid-run. stdin is inherited (not piped) for the same reason as
        ``_sudo_once``: sudo must resolve the same tty record. Refreshes stop
        once ``KEEPALIVE_WINDOW`` has passed since the last privileged action
        (``_last_sudo_action``, stamped by ``_run_dnf``) — an unattended app
        must not hold root indefinitely. A failed refresh (``sudo -K``
        elsewhere, system sleep longer than the timeout) stops it early. Both
        endings only notify: there is no in-app reauth, so the next privileged
        action hits the usual expiry path in ``_run_dnf`` and exits.
        """
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if time.monotonic() - self._last_sudo_action >= KEEPALIVE_WINDOW:
                self.notify(
                    "Sudo keepalive stopped (idle) — restart dnfseek when you "
                    "need to re-authenticate",
                    severity="warning",
                )
                return
            returncode, _, _ = await self._communicate("sudo", "-n", "-v")
            if returncode != 0:
                self.notify(
                    "Sudo session expired — please restart dnfseek",
                    severity="error",
                )
                return

    def _progress(self) -> tuple[int | None, int | None]:
        """Current ``(done, total)`` for the active phase, or ``(None, None)``.

        Download numbers come from the ``[N/M]`` counters; transaction totals
        come from the stdout summary block (so they count packages, not
        housekeeping steps).
        """
        if self._txn_phase == "transaction":
            return self._txn_done, self._txn_total
        if self._txn_phase == "download":
            return self._dl_done, self._dl_total
        return None, None

    def _parse_progress_line(self, line: str) -> bool:
        """Update transaction progress state from one streamed dnf line.

        Returns True only when the parsed progress state actually changed
        (lets ``_handle_stream_line`` skip redundant UI repaints).

        See the ``_PROGRESS_*`` constants for the formats (verified against a
        real dnf5 5.4.5 capture). stdout and stderr arrive interleaved from
        two drains, so the "Transaction Summary:" totals may land before or
        after the stderr item lines; download counters and the summary block
        therefore keep SEPARATE totals. ``_txn_total`` accumulates summary
        counts only — the run counter's ``M`` includes housekeeping steps, so
        it must never seed the transaction total.
        """
        before = (
            self._txn_phase,
            self._txn_done,
            self._txn_total,
            self._dl_done,
            self._dl_total,
        )
        if line == "Running transaction":
            self._txn_phase = "transaction"
        elif line == "Complete!":
            if self._txn_total is not None:
                self._txn_done = self._txn_total
        else:
            item = _PROGRESS_ITEM_RE.match(line)
            if item is not None:
                current, total, token = int(item[1]), int(item[2]), item[3]
                if token in _PROGRESS_VERBS:
                    self._txn_phase = "transaction"
                    self._txn_done += 1
                elif self._txn_phase != "transaction":
                    self._txn_phase = "download"
                    self._dl_done, self._dl_total = current, total
            else:
                summary = _PROGRESS_SUMMARY_RE.match(line)
                if summary is not None:
                    self._txn_total = (self._txn_total or 0) + int(summary[2])
        return before != (
            self._txn_phase,
            self._txn_done,
            self._txn_total,
            self._dl_done,
            self._dl_total,
        )

    def _handle_stream_line(self, line: str) -> None:
        """Per-line sink for ``_sudo_once`` streams.

        Appends the line to the ``#right_panel`` log, flags dnf5's
        ``Nothing to do.`` no-op (which exits 0), and feeds the transaction
        progress parser. Progress UI repaints are throttled to
        ``PROGRESS_REFRESH_INTERVAL`` (and skipped when state didn't change).
        """
        self._widget("#right_panel", RichLog).write(line)
        if line == "Nothing to do.":
            self._dnf_noop = True
        if self._parse_progress_line(line):
            now = time.monotonic()
            if (
                line == "Complete!"
                or now - self._last_progress_update >= PROGRESS_REFRESH_INTERVAL
            ):
                self._last_progress_update = now
                self._update_progress_ui()

    def _hide_progress_widgets(self) -> None:
        """Re-hide the ``#options`` progress cluster (done | bar | total)."""
        for widget_id, cls in (
            ("#progress_count", Static),
            ("#progress_bar", ProgressBar),
            ("#progress_total", Static),
        ):
            widget = self._widget(widget_id, cls)
            if not widget.has_class("hidden"):
                widget.add_class("hidden")

    def _update_progress_ui(self) -> None:
        """Un-hide and refresh the ``#options`` progress cluster.

        Reads ``_progress()``: with a known total the bar is determinate and
        ``#progress_count``/``#progress_total`` show the done/total package
        numbers (done left of the bar, total right); with total unknown the
        bar is indeterminate (animated — so it doubles as the spinner while
        running, which is why the spinner hides once the bar shows).
        """
        done, total = self._progress()
        if done is None:
            return
        count = self._widget("#progress_count", Static)
        bar = self._widget("#progress_bar", ProgressBar)
        total_label = self._widget("#progress_total", Static)
        for widget in (count, bar, total_label):
            if widget.has_class("hidden"):
                widget.remove_class("hidden")
        spinner = self._widget("#spinner", LoadingIndicator)
        if not spinner.has_class("hidden"):
            spinner.add_class("hidden")
        if total:
            shown = min(done, total)
            if bar.total != total:
                bar.total = total
            if bar.progress != shown:
                bar.progress = shown
            count.update(str(shown))
            total_label.update(str(total))
        else:
            if bar.total is not None:
                bar.total = None  # indeterminate animated bar
            count.update("")
            total_label.update("")

    @staticmethod
    def _action_status(args: list[str], name: str | None) -> str:
        """Map a dnf argv to the status-bar message shown during the run."""
        action = args[1]
        if action == "install":
            return f"Installing {name}..."
        if action == "remove":
            return f"Removing {name}..."
        if action == "reinstall":
            return f"Reinstalling {name}..."
        if action == "upgrade":
            if name is not None:
                return f"Upgrading {name}..."
            return "Upgrading all packages..."
        return f"Running: {' '.join(args)}"

    def _show_panel(self, text: str) -> None:
        """Replace the ``#right_panel`` log content (RichLog: clear + write)."""
        log = self._widget("#right_panel", RichLog)
        log.clear()
        log.write(text)

    def _show_status(self, message: str) -> None:
        """Un-hide ``#spinner`` (the ``.hidden`` rule in main.tcss sets display:none) and set ``#options_text``.

        Sets ``_status_active`` so ``_populate_options``'s match-count hint
        doesn't clobber the action message.
        """
        self._status_active = True
        self._widget("#spinner", LoadingIndicator).remove_class("hidden")
        self._widget("#options_text", Static).update(message)
        self._hide_progress_widgets()

    def _hide_status(self) -> None:
        """Re-hide ``#spinner`` and restore ``#options_text`` to ``DEFAULT_HINT``."""
        self._status_active = False
        self._widget("#spinner", LoadingIndicator).add_class("hidden")
        self._widget("#options_text", Static).update(DEFAULT_HINT)
        self._hide_progress_widgets()

    async def action_quit(self) -> None:
        """Quit immediately, cancelling workers and killing child processes.

        Prevents an in-flight dnf/sudo child (cache refresh, info fetch, or
        keepalive) from keeping the app/terminal busy after ctrl+c.
        """
        self.workers.cancel_all()
        self._terminate_processes()
        self.exit()

    def on_unmount(self) -> None:
        """Safety net: make sure no tracked child outlives the TUI."""
        self._terminate_processes()


def main() -> None:
    """Entry point — authenticate, run the TUI, print any exit result.

    ``sudo -v`` runs on the *real terminal* before the TUI starts (the wrong
    password, or a fingerprint tap, is handled here — the app itself never
    holds a password). If ``app.run()`` returns a string — i.e. a
    ``self.exit(result=<message>)`` such as the sudo-expiry path — it is
    printed to stderr after the TUI restores the terminal.
    """
    import subprocess
    import sys

    # Fast path: reuse a still-valid sudo timestamp without a PAM round-trip;
    # only fall back to the interactive prompt when it has expired.
    if subprocess.run(
        ["sudo", "-n", "-v"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode != 0:
        if subprocess.run(["sudo", "-v"]).returncode != 0:
            raise SystemExit(
                "Authentication failed - dnfseek requires sudo access"
            )
    app = DnfseekApp()
    result = app.run()
    if result is not None:
        print(result, file=sys.stderr)


if __name__ == "__main__":
    main()
