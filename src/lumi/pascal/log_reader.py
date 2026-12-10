import csv
import os
import threading
from pathlib import Path
import time
import queue
import collections
from dataclasses import dataclass
import datetime

import logging

from watchdog.observers import Observer
from watchdog.events import LoggingEventHandler, FileSystemEventHandler

from .chamber_log import process_row
from typing import TypedDict

class FileModifyHandler(FileSystemEventHandler):
    def __init__(self, log_reader:"LogReader") -> None:
        super().__init__()
        self.log_reader = log_reader

    def on_modified(self, event):
        # Event is modified, you can process it now
        if not event.is_directory and str(event.src_path).lower().endswith(".csv"):
            self.log_reader.update_log_file(event.src_path)

    def on_created(self, event):
        if not event.is_directory and str(event.src_path).lower().endswith(".csv"):
            self.log_reader.update_log_file(event.src_path)

class LogContentHeader(TypedDict):
    pass

@dataclass
class LogReaderConfig:
    queue_size : int = 10
    idle_time : float = 0.01
    log_path : str = ""

#: How often the reader looks in its folder for a newer CSV than the one it tails, s.
#: The watchdog alone is not enough: on Windows PASCAL holds the live file open while it
#: appends, and the "modified" event often never comes, so the reader never opened
#: the live file and every latest-row read failed (ITO-YSZ-01, 2026-12-09).
RESCAN_S = 2.0


def _created(path: Path) -> float:
    """When a file was created, as well as the platform says: the creation time on
    Windows (st_ctime there; st_birthtime from Python 3.12), else the last write."""
    st = path.stat()
    birth = getattr(st, "st_birthtime", None)
    if birth is not None:
        return birth
    return st.st_ctime if os.name == "nt" else st.st_mtime


def newest_log_file(log_path: str | Path) -> Path | None:
    """The CSV a log folder is writing now: the newest one created (a file path is
    itself). By creation time, not modification time: on Windows a file held open
    for appending does not always show its writes in its modification time."""
    path = Path(log_path)
    if path.is_file():
        return path
    if not path.is_dir():
        return None
    best: tuple[float, str] | None = None
    newest = None
    for f in path.glob("*.csv"):
        try:
            key = (_created(f), f.name)
        except OSError:
            continue  # gone between the listing and the stat
        if best is None or key > best:
            best, newest = key, f
    return newest


class LogReader(threading.Thread):

    def __init__(self, config:LogReaderConfig, name:str, daemon:bool):
        super().__init__(name=name, daemon=daemon)

        self._log_file_path = None
        self._csv_file = None
        self._csv_reader = None
        self._csv_header = None
        self._observer = None
        self._entries = None
        self._csv_row_readed = 0
        #: Serialises switching files: the watchdog thread and the reader's own rescan
        #: can both ask for it.
        self._switch_lock = threading.Lock()

        self.config =  config
        self.queue = queue.Queue(maxsize=config.queue_size)
        self.peek_queue = collections.deque(maxlen=config.queue_size) # this queue for component that need to get the latest image
        #: Rows skipped because they would not parse. Reported by the capability's
        #: readout so a rising count is visible rather than silent.
        self._bad_rows = 0

        self._stop_event = threading.Event()
        self._hold_event = threading.Event()
        self._io_lock = threading.Lock()
        self._reader_lock = threading.Lock()

    def update_log_file(self, log_file_path):
        # One spelling per file: the watchdog's event path and the rescan's can differ in
        # case or separators on Windows, and each mismatch would reopen the file.
        log_file_path = os.path.normcase(os.path.abspath(str(log_file_path)))
        with self._switch_lock:
            if log_file_path == self._log_file_path:
                return
            logging.info("chamber log: now tailing %s", log_file_path)
            self.close_reader()
            try:
                self.open_reader(log_file_path, 20)
            except Exception:
                # Leave _log_file_path unset so the next rescan tries again.
                self._log_file_path = None
                logging.warning("chamber log: could not open %s; trying again in %gs",
                                log_file_path, RESCAN_S, exc_info=True)
                return
            self._log_file_path = log_file_path

    def rescan(self) -> None:
        """Tail the folder's newest CSV if it is not the one being tailed."""
        try:
            newest = newest_log_file(self.config.log_path)
        except OSError:
            logging.debug("chamber log: could not list %s", self.config.log_path, exc_info=True)
            return
        if newest is not None:
            self.update_log_file(newest)

    @property
    def log_file(self) -> str | None:
        """The CSV being tailed, or None before one is found."""
        return self._log_file_path
            
    def create_directory_watcher(self):
        event_handler = FileModifyHandler(self)
        observer = Observer()
        observer.schedule(event_handler, path=self.config.log_path, recursive=True)
        observer.daemon = self.daemon
        self._observer = observer
        logging.info("Log csv file watch dog observer created")


    def close_reader(self):
        with self._reader_lock:
            if self._csv_header is not None:
                self._csv_reader= None
                self._csv_file.close()
                self._csv_file=None            
                self._csv_header=None

    def open_reader(self, file_name, timeout, jump_to_end=True):
        logging.info(f"Open a log csv file {file_name}")
        filename = Path(file_name)
        start = time.time()

        while True:
            if filename.exists():
                with self._reader_lock:
                    self._csv_file = filename.open(mode='r')
                    self._csv_reader = csv.DictReader(self._csv_file)
                    self._csv_header = self._csv_reader.fieldnames
                    self._csv_row_readed = 0
                    if jump_to_end:
                        # Skip to the end, but keep the last row as the latest reading:
                        # without it a log whose interval is 60 s answers "no row" for
                        # up to a minute after the node starts or the file changes.
                        last = None
                        for last in self._csv_reader:
                            pass
                        if last is not None:
                            self._publish(last, stream=False)
                    break
        
            if time.time() - start < timeout:
                logging.info(f"log csv file {filename} does not exist")
                time.sleep(0.1)
            else:
                raise TimeoutError(f"Cannot read the log csv file {file_name}")
            
            
    def _publish(self, raw_row, stream: bool = True) -> bool:
        """Parse one CSV row and make it the latest reading (and, with `stream`, queue
        it for the log stream). False if the row would not parse."""
        try:
            row = process_row(raw_row)
        except Exception:
            # One bad row must not end the tail. This is a *live* file: the reader
            # routinely catches a line the controller has not finished writing,
            # DictReader pads the missing columns with None, and process_row's
            # ast.literal_eval(None) raises. That used to kill this thread outright --
            # and nothing noticed, because get_log() keeps serving the last row it did
            # read and the capability's state still says is_running.
            self._bad_rows += 1
            if self._bad_rows in (1, 10) or self._bad_rows % 100 == 0:
                logging.warning(
                    "skipping an unparseable chamber-log row (%d so far); "
                    "a partially written line is normal, a rising count is not",
                    self._bad_rows, exc_info=self._bad_rows == 1,
                )
            return False
        self._entries = list(row.keys())
        headers: LogContentHeader = {}
        content = (row, headers)
        if stream and not self.queue.full():
            self.queue.put(content)
        with self._io_lock:
            self.peek_queue.appendleft(content)
        self._csv_row_readed += 1
        return True

    def run(self):
        """
            The main loop just keep reading row from the reader. reader would be changed if a new log file is detected.
        """
        self.create_directory_watcher()
        self._observer.start()
        logging.info("Log csv file watch dog started")
        # Open what the folder is writing now, rather than waiting for a write event.
        self.rescan()
        next_scan = time.monotonic() + RESCAN_S

        while True:
            # a= time.time()
            stop_flag = self._stop_event.wait(self.config.idle_time)
            if stop_flag : break

            hold_flag = self._hold_event.wait(self.config.idle_time)
            if hold_flag : 
                logging.info(f"On hold, sleep for {self.config.idle_time * 10}")
                time.sleep(self.config.idle_time * 10)
                continue
            if time.monotonic() >= next_scan:
                self.rescan()
                next_scan = time.monotonic() + RESCAN_S

            if self._csv_reader is not None:
                with self._reader_lock:
                    for row in self._csv_reader:
                        self._publish(row)
            else:
                time.sleep(min(1.0, RESCAN_S))
                continue
            # c = time.time()
            # print(b-a, c-a)

    def get_log(self):
        with self._io_lock:
            if len(self.peek_queue):
                # get the latest frame without popping
                return self.peek_queue[0]
            return (None, None)

    def hold(self):
        logging.info(f"Log reader thread ({self.ident}) receives a hold signal")
        self._hold_event.set()

    def resume(self):
        logging.info(f"Log reader thread ({self.ident}) receives a resume signal")
        self._hold_event.clear()
            
    def stop(self):
        logging.info(f"Log reader thread ({self.ident}) receives a stop signal")
        self._stop_event.set()
        self._observer.stop()
        self._observer.join()

    @property
    def entries(self):
        if self._csv_header is not None:
            # return self._csv_header
            return self._entries
        else:
            return []
        # row, headers = self.get_log()
        # if row is not None:
        #     return list(row.keys())
        # else:
        #     return []

@dataclass
class TestLogReaderConfig(LogReaderConfig):
    publish_interval : float = 1

class TestLogReader(LogReader):
    def __init__(self, config: TestLogReaderConfig, name: str, daemon: bool):
        super().__init__(config=config, name=name, daemon=daemon)

    def get_content(self):
        if self._csv_reader is not None:
            return [ row for row in self._csv_reader ]
        else:
            logging.info(f"Test logger not able to get content from the csv {self._log_file_path}")
            return []
            
    def run(self):
        """
            The main loop just keep reading row from the reader. reader would be changed if a new log file is detected.
        """
        self.open_reader(self.config.log_path, 10, jump_to_end=False)
        simulation_rows = self.get_content()
        self._entries = list(simulation_rows[0].keys())

        logging.info("Test source started")

        while True:
            stop_flag = self._stop_event.wait(self.config.idle_time)
            if stop_flag : 
                logging.info(f"Log reader thread ({self.ident}) exits the run loop")
                break


            hold_flag = self._hold_event.wait(self.config.idle_time)
            if hold_flag : 
                logging.info(f"Log reader thread ({self.ident}) on hold, sleep for {self.config.idle_time * 10}")
                time.sleep(self.config.idle_time * 10)
                continue

            with self._reader_lock:
                row = dict( **simulation_rows[self._csv_row_readed % len(simulation_rows)] )
                row = process_row(row)

                content = (row, {})

                if not self.queue.full():
                    self.queue.put(content)
                with self._io_lock:
                    self.peek_queue.appendleft(content)

                self._csv_row_readed += 1
                time.sleep(self.config.publish_interval)

    def stop(self):
        logging.info(f"Log reader thread ({self.ident}) receives a stop signal")
        self._stop_event.set()

