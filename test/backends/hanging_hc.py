"""A stand-in core whose history read of one terminal hangs, as herdr-core 0.1.23 does.

What it copies (``stitch.rs``, ``input.rs``, ``api.rs``): a history read (``lines`` > 0) holds
the terminal's input queue until the view is scrolled back. Later history reads, sends and keys
of that terminal wait behind it, also when their caller is gone. ``lines=0`` is answered from
the screen without that queue, and so is a history read in some states (``only_screen``): the
agent works, is blocked or in error, or the program can't be scrolled. A plain connection answers one request at a time.
"""

import threading
from collections import defaultdict
from test.backends.fake_hc import FakeHc
from typing import Any, Dict, List, Optional

from cli_agent_orchestrator.backends.base import TerminalReplyTimeoutError
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend, cao_home_label


class HangingCore(FakeHc):
    """Shared by the connections of :meth:`connect`. ``hang(address)`` ... ``free(address)``."""

    SCREEN = "what the screen shows"

    def __init__(self) -> None:
        super().__init__()
        self._free: Dict[str, threading.Event] = defaultdict(self._new_free)
        self.waiting: Dict[str, int] = defaultdict(int)  # history reads the core still holds
        self.most_waiting = 0
        self.typed: List[str] = []
        self.slow: Dict[str, float] = {}  # seconds a read of more than one line takes, no hang
        self.only_screen: Dict[str, Optional[str]] = {}  # address -> ``why`` of such an answer
        self.timeout_scale = 0.01  # 10 s of the real clock are 0.1 s here
        self._guard = threading.Lock()

    @staticmethod
    def _new_free() -> threading.Event:
        event = threading.Event()
        event.set()
        return event

    def add(self, window: str, terminal_id: str) -> str:
        labels = {"cao.managed": "1", "cao.home": cao_home_label(), "cao.session": "cao-a"}
        labels.update({"cao.window": window, "cao.terminal_id": terminal_id})
        status = {"state": "idle"}
        return str(
            self.add_terminal(labels, text=f"history\n{self.SCREEN}", status=status)["address"]
        )

    @property
    def texts(self) -> List[str]:
        """What was typed without the Enter keys of their own (Claude Code gets one)."""
        return [text for text in self.typed if text != "enter"]

    def hang(self, address: str) -> None:
        self._free[address].clear()

    def free(self, address: str) -> None:
        self._free[address].set()
        with self._guard:
            self.waiting[address] = 0

    def history_reads(self, address: str) -> int:
        return sum(
            1 for p in self.calls_to("terminal.read") if p["terminal"] == address and p["lines"]
        )

    def full_reads(self, address: str) -> int:
        """Without the one-line tries that find out if the hang is over."""
        return sum(
            1 for p in self.calls_to("terminal.read") if p["terminal"] == address and p["lines"] > 1
        )

    def connect(self) -> "Connection":
        return Connection(self)

    def backend(self) -> HerdrAppBackend:
        return HerdrAppBackend(
            client=self.connect(),  # type: ignore[arg-type]
            input_client_factory=self.connect,  # type: ignore[arg-type,return-value]
            read_client_factory=self.connect,  # type: ignore[arg-type,return-value]
        )

    def call(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0
    ) -> Any:
        params = params or {}
        address = str(params.get("terminal", ""))
        history = method == "terminal.read" and params["lines"] > 0
        if history and address in self.only_screen:
            self.calls.append((method, dict(params)))
            why = self.only_screen[address]
            return {"text": self.SCREEN, "complete": False, "how": "screen", "why": why}
        if history or method in ("terminal.send", "terminal.keys"):
            if not self._free[address].is_set() and history:
                with self._guard:
                    self.waiting[address] += 1
                    self.most_waiting = max(self.most_waiting, self.waiting[address])
            if not self._free[address].wait(timeout * self.timeout_scale):
                self.calls.append((method, dict(params)))
                raise TerminalReplyTimeoutError(
                    f"herdr-core lost {method}: herdr-core sent nothing for {timeout}s"
                )
        if history and params["lines"] > 1 and self.slow.get(address, 0) > timeout:
            self.calls.append((method, dict(params)))
            raise TerminalReplyTimeoutError(f"herdr-core sent nothing for {timeout}s")
        result = super().call(method, params, timeout)
        if method == "terminal.read" and params["lines"] == 0:
            return {"text": self.SCREEN, "complete": False, "how": "screen"}
        if method == "terminal.send":
            self.typed.append(params["text"])
        elif method == "terminal.keys":
            self.typed.extend(params["keys"])
        return result


class Connection:
    """One plain connection: a second request waits for the answer to the first."""

    def __init__(self, core: HangingCore) -> None:
        self._core = core
        self._one = threading.Lock()
        self.session = core.session
        self.hello = core.hello

    def call(
        self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0
    ) -> Any:
        with self._one:
            return self._core.call(method, params, timeout)

    def close(self) -> None:
        pass
